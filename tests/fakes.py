"""测试用合成内存：按 Godot 4.1.1 实测布局搭建最小 ShellSpawner + RoundManager + DealerIntelligence。"""

from __future__ import annotations

import struct

from app.memory import (
    DEALER_HOLDING_SHOTGUN_INDEX,
    DEALER_KNOWN_SHELL_INDEX,
    DEALER_MAIN_LOOP_FINISHED_INDEX,
    DEALER_TARGET_INDEX,
    DEALER_USED_ITEM_INDEX,
    ROUNDMANAGER_CURRENT_ROUND_INDEX,
    ROUNDMANAGER_ITEMS_INDEX,
    ROUNDMANAGER_SHELLSPAWNER_INDEX,
    SHELLSPAWNER_AI_INDEX,
    SHELLSPAWNER_ROUND_MANAGER_INDEX,
    SHELLSPAWNER_SEQ_ALIAS_INDEX,
    SHELLSPAWNER_SEQ_INDEX,
    SHELLSPAWNER_TEMP_INDEX,
    TYPE_ARRAY,
    TYPE_BOOL,
    TYPE_FLOAT,
    TYPE_INT,
    TYPE_NIL,
    TYPE_OBJECT,
    TYPE_STRING,
    VARIANT_SIZE,
    DIALOGUE_LOOPING_INDEX,
    DIALOGUE_UI_INDEX,
    SHELLSPAWNER_DIALOGUE_INDEX,
    MemoryRegion,
)


def _align(value: int, alignment: int = 16) -> int:
    return (value + alignment - 1) // alignment * alignment


class FakeProcess:
    """最小可读内存模型：单块可读区域，支持写入构造测试数据。"""

    def __init__(self, base: int = 0x10000000, size: int = 2 * 1024 * 1024):
        self.base = base
        self.size = size
        self.data = bytearray(size)
        self.cursor = 0x1000
        self.closed = False
        self.is_wow64 = False
        self.image_path_value = None

    def alloc(self, size: int, alignment: int = 16) -> int:
        self.cursor = _align(self.cursor, alignment)
        address = self.base + self.cursor
        self.cursor += max(size, 1)
        if self.cursor > self.size:
            raise MemoryError("FakeProcess 空间不足")
        return address

    def write(self, address: int, payload: bytes) -> None:
        offset = address - self.base
        self.data[offset : offset + len(payload)] = payload

    def read(self, address: int, size: int):
        if address < self.base or size < 0 or address + size > self.base + self.size:
            return None
        offset = address - self.base
        return bytes(self.data[offset : offset + size])

    def read_u32(self, address: int):
        raw = self.read(address, 4)
        return None if raw is None else struct.unpack("<I", raw)[0]

    def read_u64(self, address: int):
        raw = self.read(address, 8)
        return None if raw is None else struct.unpack("<Q", raw)[0]

    def image_path(self):
        return self.image_path_value

    def regions(self, include_image: bool = False):
        return [MemoryRegion(self.base, self.size, 0x20000)]

    def close(self) -> None:
        self.closed = True


class FakeGodotGame:
    """按实测布局搭建一个最小 ShellSpawner + RoundManager + DealerIntelligence。"""

    def __init__(self, temp=("live", "live", "blank", "blank"), seq=("live", "blank")):
        self.proc = FakeProcess()
        self.live_ptr = self._write_utf32("live")
        self.blank_ptr = self._write_utf32("blank")
        self._string_ptrs = {"live": self.live_ptr, "blank": self.blank_ptr}
        self.dummy_object = self.proc.alloc(0x40)

        self.temp_ap, self.temp_vec = self._write_string_array(temp, typed=TYPE_STRING)
        self.seq_ap, self.seq_vec = self._write_string_array(seq, typed=TYPE_STRING)
        self.items_ap, self.items_vec = self._write_string_array((), typed=TYPE_NIL)

        self.label_text_offset = 0x120
        self.label_obj = self.proc.alloc(0x200)
        self.dialogue_looping = False
        self.dialogue_members = self._write_dialogue_members()
        self.dialogue_obj = self._write_object_with_script_instance(self.dialogue_members)
        self.rm_members = self._write_rm_members()
        self.rm_obj = self._write_object_with_script_instance(self.rm_members)
        self.ai_members = self._write_ai_members()
        self.ai_obj = self._write_object_with_script_instance(self.ai_members)

        self.shell_members = self._write_shell_spawner_members()
        self.shell_slot_base = self.shell_members + SHELLSPAWNER_TEMP_INDEX * VARIANT_SIZE

    # ------------------------------------------------------------------ 构造工具

    def _write_utf32(self, text: str) -> int:
        raw = text.encode("utf-32-le") + b"\x00\x00\x00\x00"
        address = self.proc.alloc(len(raw))
        self.proc.write(address, raw)
        return address

    def _variant_bytes(self, vtype: int, data: bytes = b"") -> bytes:
        return struct.pack("<I", vtype) + b"\x00" * 4 + data.ljust(16, b"\x00")[:16]

    def _write_string_array(self, values, typed: int = TYPE_STRING):
        count = len(values)
        raw = self.proc.alloc(8 + max(count, 1) * VARIANT_SIZE)
        struct.pack_into("<II", self.proc.data, raw - self.proc.base, 1, count)
        vector = raw + 8
        for index, value in enumerate(values):
            pointer = self._string_ptrs.get(value)
            if pointer is None:
                pointer = self._write_utf32(value)
                self._string_ptrs[value] = pointer
            variant = self._variant_bytes(TYPE_STRING, struct.pack("<Q", pointer))
            self.proc.write(vector + index * VARIANT_SIZE, variant)
        array_private = self.proc.alloc(64)
        header = bytearray(64)
        struct.pack_into("<I", header, 0, 1)
        struct.pack_into("<Q", header, 16, vector)
        struct.pack_into("<I", header, 32, typed)
        self.proc.write(array_private, bytes(header))
        return array_private, vector

    def _write_variant(self, address: int, vtype: int, data: bytes = b"") -> None:
        self.proc.write(address, self._variant_bytes(vtype, data))

    def _write_shell_spawner_members(self) -> int:
        count = SHELLSPAWNER_SEQ_ALIAS_INDEX + 1
        raw = self.proc.alloc(8 + count * VARIANT_SIZE)
        struct.pack_into("<II", self.proc.data, raw - self.proc.base, 1, count)
        vector = raw + 8
        slot = lambda index: vector + index * VARIANT_SIZE
        self._write_variant(
            slot(SHELLSPAWNER_DIALOGUE_INDEX),
            TYPE_OBJECT,
            struct.pack("<QQ", 555, self.dialogue_obj),
        )
        self._write_variant(slot(SHELLSPAWNER_ROUND_MANAGER_INDEX), TYPE_OBJECT, struct.pack("<QQ", 111, self.rm_obj))
        self._write_variant(slot(SHELLSPAWNER_AI_INDEX), TYPE_OBJECT, struct.pack("<QQ", 222, self.ai_obj))
        self._write_variant(slot(13), TYPE_OBJECT, struct.pack("<QQ", 333, self.dummy_object))
        self._write_variant(slot(14), TYPE_INT, struct.pack("<q", 0))
        self._write_variant(slot(SHELLSPAWNER_TEMP_INDEX), TYPE_ARRAY, struct.pack("<Q", self.temp_ap))
        self._write_variant(slot(SHELLSPAWNER_SEQ_INDEX), TYPE_ARRAY, struct.pack("<Q", self.seq_ap))
        self._write_variant(slot(SHELLSPAWNER_SEQ_ALIAS_INDEX), TYPE_ARRAY, struct.pack("<Q", self.seq_ap))
        return vector

    def _write_dialogue_members(self) -> int:
        count = DIALOGUE_LOOPING_INDEX + 1
        raw = self.proc.alloc(8 + count * VARIANT_SIZE)
        struct.pack_into("<II", self.proc.data, raw - self.proc.base, 1, count)
        vector = raw + 8
        slot = lambda index: vector + index * VARIANT_SIZE
        self._write_variant(slot(0), TYPE_OBJECT, struct.pack("<QQ", 601, self.dummy_object))
        self._write_variant(slot(1), TYPE_ARRAY, struct.pack("<Q", self.items_ap))
        self._write_variant(slot(DIALOGUE_UI_INDEX), TYPE_OBJECT, struct.pack("<QQ", 602, self.label_obj))
        self._write_variant(slot(3), TYPE_OBJECT, struct.pack("<QQ", 603, self.dummy_object))
        self._write_variant(slot(4), TYPE_FLOAT, struct.pack("<d", 0.05))
        self._write_variant(slot(5), TYPE_FLOAT, struct.pack("<d", 0.03))
        self._write_variant(slot(6), TYPE_BOOL, bytes([0]))
        self._write_variant(slot(7), TYPE_INT, struct.pack("<q", 0))
        self._write_variant(slot(8), TYPE_BOOL, bytes([0]))
        self._write_variant(slot(DIALOGUE_LOOPING_INDEX), TYPE_BOOL, bytes([0]))
        return vector

    def set_dialogue(self, text, looping=False) -> None:
        """设置对话 Label 的文本与 Dialogue.looping（模拟 ShowText_Forever / HideText）。"""
        pointer = 0 if not text else self._write_utf32(text)
        self.proc.write(self.label_obj + self.label_text_offset, struct.pack("<Q", pointer))
        self.dialogue_looping = bool(looping)
        self._write_variant(
            self.dialogue_members + DIALOGUE_LOOPING_INDEX * VARIANT_SIZE,
            TYPE_BOOL,
            bytes([1 if looping else 0]),
        )

    def _write_rm_members(self) -> int:
        count = ROUNDMANAGER_ITEMS_INDEX + 1
        raw = self.proc.alloc(8 + count * VARIANT_SIZE)
        struct.pack_into("<II", self.proc.data, raw - self.proc.base, 1, count)
        vector = raw + 8
        slot = lambda index: vector + index * VARIANT_SIZE
        self._write_variant(slot(ROUNDMANAGER_SHELLSPAWNER_INDEX), TYPE_OBJECT, struct.pack("<QQ", 444, self.dummy_object))
        self._write_variant(slot(ROUNDMANAGER_CURRENT_ROUND_INDEX), TYPE_INT, struct.pack("<q", 1))
        self._write_variant(slot(ROUNDMANAGER_ITEMS_INDEX), TYPE_ARRAY, struct.pack("<Q", self.items_ap))
        return vector

    def _write_ai_members(self) -> int:
        count = DEALER_USED_ITEM_INDEX + 1
        raw = self.proc.alloc(8 + count * VARIANT_SIZE)
        struct.pack_into("<II", self.proc.data, raw - self.proc.base, 1, count)
        vector = raw + 8
        slot = lambda index: vector + index * VARIANT_SIZE
        for index in (DEALER_HOLDING_SHOTGUN_INDEX, DEALER_MAIN_LOOP_FINISHED_INDEX, DEALER_USED_ITEM_INDEX):
            self._write_variant(slot(index), TYPE_BOOL, bytes([0]))
        for index in (DEALER_TARGET_INDEX, DEALER_KNOWN_SHELL_INDEX):
            self._write_variant(slot(index), TYPE_STRING, struct.pack("<Q", 0))
        return vector

    def _write_object_with_script_instance(self, members: int) -> int:
        obj = self.proc.alloc(0x100)
        script_instance = self.proc.alloc(0x40)
        struct.pack_into("<Q", self.proc.data, obj + 0x68 - self.proc.base, script_instance)
        struct.pack_into("<Q", self.proc.data, script_instance + 0x10 - self.proc.base, obj)
        struct.pack_into("<Q", self.proc.data, script_instance + 0x28 - self.proc.base, members)
        return obj

    # ------------------------------------------------------------------ 变更工具

    def set_sequence(self, values) -> None:
        count = len(values)
        raw = self.seq_vec - 8
        struct.pack_into("<II", self.proc.data, raw - self.proc.base, 1, count)
        for index, value in enumerate(values):
            pointer = self._string_ptrs[value]
            variant = self._variant_bytes(TYPE_STRING, struct.pack("<Q", pointer))
            self.proc.write(self.seq_vec + index * VARIANT_SIZE, variant)

    def set_current_round(self, value: int) -> None:
        self._write_variant(
            self.rm_members + ROUNDMANAGER_CURRENT_ROUND_INDEX * VARIANT_SIZE,
            TYPE_INT,
            struct.pack("<q", int(value)),
        )

    def set_temp_sequence(self, values) -> None:
        array_private, vector = self._write_string_array(values, typed=TYPE_STRING)
        self.temp_ap = array_private
        self.temp_vec = vector
        self._write_variant(
            self.shell_members + SHELLSPAWNER_TEMP_INDEX * VARIANT_SIZE,
            TYPE_ARRAY,
            struct.pack("<Q", array_private),
        )

    def set_items(self, values) -> None:
        array_private, vector = self._write_string_array(values, typed=TYPE_NIL)
        self.items_ap = array_private
        self.items_vec = vector
        # 更新 RM 成员 56 的 ARRAY 指针
        self._write_variant(self.rm_members + ROUNDMANAGER_ITEMS_INDEX * VARIANT_SIZE, TYPE_ARRAY, struct.pack("<Q", array_private))

    def set_dealer(self, *, holding=None, main_loop_finished=None, used_item=None, target=None, known_shell=None) -> None:
        def write_bool(index, value):
            if value is not None:
                self._write_variant(self.ai_members + index * VARIANT_SIZE, TYPE_BOOL, bytes([1 if value else 0]))

        def write_string(index, value):
            if value is not None:
                pointer = self._write_utf32(value) if value else 0
                self._write_variant(self.ai_members + index * VARIANT_SIZE, TYPE_STRING, struct.pack("<Q", pointer))

        write_bool(DEALER_HOLDING_SHOTGUN_INDEX, holding)
        write_bool(DEALER_MAIN_LOOP_FINISHED_INDEX, main_loop_finished)
        write_bool(DEALER_USED_ITEM_INDEX, used_item)
        write_string(DEALER_TARGET_INDEX, target)
        write_string(DEALER_KNOWN_SHELL_INDEX, known_shell)
