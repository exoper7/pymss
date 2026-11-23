import sys
import os
import csv
import random
import socket
import struct
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime

import serial
import serial.tools.list_ports # Do wykrywania portów COM
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QGridLayout, QFrame, QSplitter,
    QLineEdit, QPushButton, QToolButton, QButtonGroup, QComboBox, QLabel, QCheckBox, QMenu,
    QTableWidget, QTableWidgetItem, QDialog, QDialogButtonBox, QAbstractItemView,
    QMessageBox, QSpinBox, QPlainTextEdit, QFileDialog
)
from PyQt6.QtCore import Qt, QTimer, QObject, QRect, QPointF, pyqtSignal
from PyQt6.QtGui import (
    QIcon, QColor, QFont, QFontDatabase, QPainter, QPalette, QPen, QPixmap, QPolygonF,
    QTextCursor, QTextCharFormat, QKeySequence, QShortcut
)


def resource_path(name):
    """Ścieżka do zasobu - działa zarówno ze skryptu, jak i z exe zbudowanego przez PyInstaller."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


# --- Definicje tabel, typów danych i kolejności bajtów ---

TABLES = { # kod: etykieta (nazwy jak w pymms)
    "CO": "0x01 (Coils)",
    "DI": "0x02 (Discrete Inputs)",
    "HR": "0x03 (Holding Registers)",
    "IR": "0x04 (Input Registers)",
}

UNDEFINED_MODES = { # kod: etykieta - reakcja na zapytanie o niezdefiniowane rejestry
    "zeros": "Respond with zeros",
    "ignore": "Ignore request (no response)",
    "error": "Respond with exception 02 (Illegal Data Address)",
}
BIT_TABLES = ("CO", "DI")
TABLE_ORDER = list(TABLES.keys())

TABLE_CSV_NAMES = {"CO": "coil", "DI": "discrete_input", "IR": "input_register", "HR": "holding_register"}
TABLE_ALIASES = {
    "coil": "CO", "coils": "CO", "co": "CO", "0x": "CO", "0": "CO",
    "discrete_input": "DI", "discrete_inputs": "DI", "discrete input": "DI", "di": "DI", "1x": "DI", "1": "DI",
    "input_register": "IR", "input_registers": "IR", "input register": "IR", "ir": "IR", "3x": "IR", "3": "IR",
    "holding_register": "HR", "holding_registers": "HR", "holding register": "HR", "hr": "HR", "4x": "HR", "4": "HR",
}

DATA_TYPES = { # kod: (etykieta, liczba rejestrów, format struct)
    "UINT16": ("UINT16 (16-bit Unsigned)", 1, ">H"),
    "INT16": ("INT16 (16-bit Signed)", 1, ">h"),
    "UINT32": ("UINT32 (32-bit Unsigned)", 2, ">I"),
    "INT32": ("INT32 (32-bit Signed)", 2, ">i"),
    "FLOAT32": ("FLOAT32 (32-bit Float)", 2, ">f"),
    "UINT64": ("UINT64 (64-bit Unsigned)", 4, ">Q"),
    "INT64": ("INT64 (64-bit Signed)", 4, ">q"),
    "FLOAT64": ("FLOAT64 (64-bit Double)", 4, ">d"),
}

BYTE_ORDERS = { # kod: etykieta (te same nazwy co w pymms)
    "ABCD": "ABCD (No Swap)",
    "CDAB": "CDAB (Word Swap)",
    "BADC": "BADC (Byte Swap within Words)",
    "DCBA": "DCBA (Full Byte Reverse)",
}

FUNCTION_NAMES = {
    0x01: "Read Coils",
    0x02: "Read Discrete Inputs",
    0x03: "Read Holding Registers",
    0x04: "Read Input Registers",
    0x05: "Write Single Coil",
    0x06: "Write Single Register",
    0x0F: "Write Multiple Coils",
    0x10: "Write Multiple Registers",
    0x16: "Mask Write Register",
    0x17: "Read/Write Multiple Registers",
}

EXCEPTION_NAMES = {
    0x01: "Illegal Function",
    0x02: "Illegal Data Address",
    0x03: "Illegal Data Value",
    0x04: "Slave Device Failure",
}


# --- Funkcje pomocnicze do konwersji danych ---
# Kolejność bajtów zgodna z pymms, dzięki czemu oba narzędzia interpretują dane identycznie.

def apply_byte_order(data, order):
    """Przestawia bajty 32/64-bitowej wartości. Operacja jest swoją własną odwrotnością (odczyt = zapis)."""
    n = len(data)
    if n <= 2 or order == "ABCD":
        return data
    if order == "CDAB": # zamiana połówek (32-bit: W1 W0, 64-bit: W2 W3 W0 W1)
        half = n // 2
        return data[half:] + data[:half]
    if order == "BADC": # zamiana bajtów w każdym słowie
        return b"".join(data[i:i+2][::-1] for i in range(0, n, 2))
    if order == "DCBA": # pełne odwrócenie
        return data[::-1]
    return data

def register_count(dtype):
    return 1 if dtype == "BOOL" else DATA_TYPES[dtype][1]

def parse_value(dtype, text):
    """Zamienia tekst na wartość danego typu. Rzuca ValueError przy błędnych danych."""
    text = str(text).strip()
    if dtype == "BOOL":
        t = text.lower()
        if t in ("1", "true", "on", "yes", "t"):
            return True
        if t in ("0", "false", "off", "no", "f", ""):
            return False
        raise ValueError(f"Invalid boolean value: '{text}'")
    if text == "":
        return 0.0 if dtype.startswith("FLOAT") else 0
    if dtype.startswith("FLOAT"):
        return float(text.replace(",", "."))
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return int(text, 0) # 0x..., 0b...
    except ValueError:
        f = float(text.replace(",", "."))
        if f.is_integer():
            return int(f)
        raise ValueError(f"'{text}' is not an integer value")

def value_to_registers(dtype, order, value):
    try:
        raw = struct.pack(DATA_TYPES[dtype][2], value)
    except struct.error:
        raise ValueError(f"Value {value} is out of range for {dtype}")
    raw = apply_byte_order(raw, order)
    return [int.from_bytes(raw[i:i+2], "big") for i in range(0, len(raw), 2)]

def registers_to_value(dtype, order, registers):
    raw = b"".join(r.to_bytes(2, "big") for r in registers)
    raw = apply_byte_order(raw, order)
    return struct.unpack(DATA_TYPES[dtype][2], raw)[0]

def format_value(dtype, value):
    if dtype == "BOOL":
        return "True" if value else "False"
    if dtype == "FLOAT32":
        return f"{value:.7g}"
    if dtype == "FLOAT64":
        return repr(value)
    return str(value)

def pack_bits(bits):
    out = bytearray((len(bits) + 7) // 8)
    for i, bit in enumerate(bits):
        if bit:
            out[i // 8] |= 1 << (i % 8)
    return bytes(out)

def unpack_bits(data, count):
    return [bool((data[i // 8] >> (i % 8)) & 1) for i in range(count)]

def to_hex(data):
    return " ".join(f"{b:02X}" for b in data)


# --- CRC16 Modbus (RTU) ---

def _make_crc_table():
    table = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
        table.append(crc)
    return table

_CRC_TABLE = _make_crc_table()

def crc16(data):
    crc = 0xFFFF
    for b in data:
        crc = (crc >> 8) ^ _CRC_TABLE[(crc ^ b) & 0xFF]
    return crc

def crc_ok(frame):
    return len(frame) >= 4 and crc16(frame[:-2]) == (frame[-2] | (frame[-1] << 8))

def rtu_request_length(buf):
    """Oczekiwana długość ramki zapytania RTU na podstawie kodu funkcji (None - nieznana/za mało danych)."""
    if len(buf) < 2:
        return None
    fc = buf[1]
    if fc in (0x01, 0x02, 0x03, 0x04, 0x05, 0x06):
        return 8
    if fc in (0x0F, 0x10):
        return 9 + buf[6] if len(buf) >= 7 else None
    if fc == 0x16:
        return 10
    if fc == 0x17:
        return 13 + buf[10] if len(buf) >= 11 else None
    return None


# --- Model danych slave'a ---

class ModbusError(Exception):
    def __init__(self, code):
        super().__init__(EXCEPTION_NAMES.get(code, f"Exception {code}"))
        self.code = code


class IgnoreRequest(Exception):
    """Zapytanie ma pozostać bez odpowiedzi (niezdefiniowane rejestry w trybie 'ignore')."""


RANDOM_MIN_INTERVAL_MS = 100


@dataclass
class RandomConfig:
    """Generator losowych wartości rejestru: wartość z zakresu [minimum, maximum] co interval_ms."""
    minimum: object = 0         # int lub float - zgodnie z typem rejestru (BOOL: ignorowane)
    maximum: object = 100
    interval_ms: int = 1000
    decimals: int = 2           # zaokrąglenie wartości FLOAT32 / FLOAT64


def random_value(d, cfg):
    """Nowa losowa wartość dla definicji rejestru d."""
    if d.dtype == "BOOL":
        return random.random() < 0.5
    if d.dtype.startswith("FLOAT"):
        return round(random.uniform(cfg.minimum, cfg.maximum), cfg.decimals)
    return random.randint(int(cfg.minimum), int(cfg.maximum))


def describe_random(d, cfg):
    if d.dtype == "BOOL":
        return f"True/False · {cfg.interval_ms} ms"
    return f"{format_value(d.dtype, cfg.minimum)} … {format_value(d.dtype, cfg.maximum)} · {cfg.interval_ms} ms"


@dataclass(eq=False)
class RegisterDef:
    table: str          # CO / DI / IR / HR
    address: int
    dtype: str          # BOOL / UINT16 / ... / FLOAT64
    order: str = "ABCD"
    description: str = ""
    slave_id: int = 1   # urządzenie (Unit ID), do którego należy rejestr
    random: RandomConfig = None # generator losowych wartości (None - wyłączony)

    @property
    def count(self):
        return register_count(self.dtype)

    @property
    def addresses(self):
        return range(self.address, self.address + self.count)


class DataStore:
    """Pamięć symulowanych urządzeń (thread-safe). Definicje rejestrów są widokami na surową pamięć.
    Każde urządzenie (Slave ID) ma osobną pamięć - umożliwia symulację wielu urządzeń na jednej magistrali."""
    def __init__(self):
        self.lock = threading.RLock()
        self.mem = {}       # (slave, tabela) -> {adres: wartość}
        self.defs = []
        self.default_slave = 1 # urządzenie domyślne - odpowiada zawsze, nawet bez zdefiniowanych rejestrów
        self.undefined_mode = "zeros" # klucz z UNDEFINED_MODES
        self.written = {}   # (slave, tabela, adres) -> czas ostatniego zapisu przez mastera
        self.dirty = False

    def _mem(self, slave, table):
        return self.mem.setdefault((slave, table), {})

    def device_ids(self):
        """Urządzenia obsługiwane przez symulator: Slave ID z mapy rejestrów + urządzenie domyślne."""
        with self.lock:
            return sorted({d.slave_id for d in self.defs} | {self.default_slave})

    def device(self, slave):
        return DeviceMemory(self, slave)

    # --- Zarządzanie definicjami (GUI) ---

    def find_overlap(self, new, ignore=None):
        with self.lock:
            for d in self.defs:
                if d is ignore or d.table != new.table or d.slave_id != new.slave_id:
                    continue
                if d.address < new.address + new.count and new.address < d.address + d.count:
                    return d
        return None

    def _encode(self, d, value):
        if d.table in BIT_TABLES:
            return [bool(value)]
        return value_to_registers(d.dtype, d.order, value)

    def _add(self, d, value):
        if d.address + d.count > 65536:
            raise ValueError(f"Address {d.address} + {d.count} registers exceeds 65535")
        words = self._encode(d, value)
        conflict = self.find_overlap(d)
        if conflict:
            raise ValueError(f"Slave {d.slave_id} {TABLES[d.table]} {d.address} overlaps with existing definition "
                             f"at address {conflict.address} ({conflict.dtype})")
        mem = self._mem(d.slave_id, d.table)
        for i, w in enumerate(words):
            mem[d.address + i] = w
        self.defs.append(d)
        self.defs.sort(key=lambda x: (x.slave_id, TABLE_ORDER.index(x.table), x.address))

    def _remove(self, d):
        mem = self._mem(d.slave_id, d.table)
        for a in d.addresses:
            mem.pop(a, None)
            self.written.pop((d.slave_id, d.table, a), None)
        self.defs = [x for x in self.defs if x is not d]

    def add_definition(self, d, value):
        with self.lock:
            self._add(d, value)

    def replace_definition(self, old, new, value):
        with self.lock:
            self._encode(new, value) # walidacja przed zmianą
            conflict = self.find_overlap(new, ignore=old)
            if conflict:
                raise ValueError(f"Address range overlaps with existing definition at address {conflict.address} ({conflict.dtype})")
            self._remove(old)
            self._add(new, value)

    def remove_definitions(self, defs):
        with self.lock:
            for d in defs:
                self._remove(d)

    def clear(self):
        with self.lock:
            self.mem = {}
            self.defs = []
            self.written = {}

    def get_value(self, d):
        with self.lock:
            mem = self._mem(d.slave_id, d.table)
            if d.table in BIT_TABLES:
                return bool(mem.get(d.address, False))
            return registers_to_value(d.dtype, d.order, [mem.get(a, 0) for a in d.addresses])

    def set_value(self, d, value):
        with self.lock:
            words = self._encode(d, value)
            mem = self._mem(d.slave_id, d.table)
            for i, w in enumerate(words):
                mem[d.address + i] = w

    def raw_text(self, d):
        with self.lock:
            mem = self._mem(d.slave_id, d.table)
            if d.table in BIT_TABLES:
                return "1" if mem.get(d.address, False) else "0"
            return " ".join(f"0x{mem.get(a, 0):04X}" for a in d.addresses)

    def last_write_time(self, d):
        with self.lock:
            return max(self.written.get((d.slave_id, d.table, a), 0.0) for a in d.addresses)

    def consume_dirty(self):
        with self.lock:
            dirty, self.dirty = self.dirty, False
            return dirty


class DeviceMemory:
    """Dostęp z protokołu Modbus (wątki serwera) do pamięci jednego urządzenia."""
    def __init__(self, store, slave):
        self.store = store
        self.slave = slave
        self.lock = store.lock

    def _mem(self, table):
        return self.store._mem(self.slave, table)

    def _check(self, table, address, count):
        if address + count > 65536:
            raise ModbusError(0x02)
        if self.store.undefined_mode != "zeros":
            mem = self._mem(table)
            for a in range(address, address + count):
                if a not in mem:
                    if self.store.undefined_mode == "ignore":
                        raise IgnoreRequest()
                    raise ModbusError(0x02)

    def _mark_written(self, table, address, count):
        now = time.monotonic()
        for a in range(address, address + count):
            self.store.written[(self.slave, table, a)] = now
        self.store.dirty = True

    def read_bits(self, table, address, count):
        with self.lock:
            self._check(table, address, count)
            mem = self._mem(table)
            return [bool(mem.get(a, False)) for a in range(address, address + count)]

    def read_registers(self, table, address, count):
        with self.lock:
            self._check(table, address, count)
            mem = self._mem(table)
            return [mem.get(a, 0) for a in range(address, address + count)]

    def write_coils(self, address, values):
        with self.lock:
            self._check("CO", address, len(values))
            mem = self._mem("CO")
            for i, v in enumerate(values):
                mem[address + i] = bool(v)
            self._mark_written("CO", address, len(values))

    def write_registers(self, address, values):
        with self.lock:
            self._check("HR", address, len(values))
            mem = self._mem("HR")
            for i, v in enumerate(values):
                mem[address + i] = v & 0xFFFF
            self._mark_written("HR", address, len(values))

    def mask_write_register(self, address, and_mask, or_mask):
        with self.lock:
            self._check("HR", address, 1)
            mem = self._mem("HR")
            current = mem.get(address, 0)
            mem[address] = (current & and_mask) | (or_mask & ~and_mask & 0xFFFF)
            self._mark_written("HR", address, 1)


# --- Obsługa protokołu (PDU) ---

def process_pdu(store, pdu):
    """store - DeviceMemory urządzenia, do którego skierowano zapytanie.
    Przetwarza PDU zapytania i zwraca PDU odpowiedzi (normalnej lub wyjątku) albo None - brak odpowiedzi."""
    fc = pdu[0]
    try:
        if fc in (0x01, 0x02):
            if len(pdu) != 5:
                raise ModbusError(0x03)
            address, count = struct.unpack(">HH", pdu[1:5])
            if not 1 <= count <= 2000:
                raise ModbusError(0x03)
            bits = store.read_bits("CO" if fc == 0x01 else "DI", address, count)
            data = pack_bits(bits)
            return bytes([fc, len(data)]) + data

        if fc in (0x03, 0x04):
            if len(pdu) != 5:
                raise ModbusError(0x03)
            address, count = struct.unpack(">HH", pdu[1:5])
            if not 1 <= count <= 125:
                raise ModbusError(0x03)
            regs = store.read_registers("HR" if fc == 0x03 else "IR", address, count)
            return bytes([fc, 2 * count]) + struct.pack(f">{count}H", *regs)

        if fc == 0x05:
            if len(pdu) != 5:
                raise ModbusError(0x03)
            address, value = struct.unpack(">HH", pdu[1:5])
            if value not in (0x0000, 0xFF00):
                raise ModbusError(0x03)
            store.write_coils(address, [value == 0xFF00])
            return bytes(pdu)

        if fc == 0x06:
            if len(pdu) != 5:
                raise ModbusError(0x03)
            address, value = struct.unpack(">HH", pdu[1:5])
            store.write_registers(address, [value])
            return bytes(pdu)

        if fc == 0x0F:
            if len(pdu) < 6:
                raise ModbusError(0x03)
            address, count, byte_count = struct.unpack(">HHB", pdu[1:6])
            if not 1 <= count <= 1968 or byte_count != (count + 7) // 8 or len(pdu) != 6 + byte_count:
                raise ModbusError(0x03)
            store.write_coils(address, unpack_bits(pdu[6:], count))
            return bytes(pdu[:5])

        if fc == 0x10:
            if len(pdu) < 6:
                raise ModbusError(0x03)
            address, count, byte_count = struct.unpack(">HHB", pdu[1:6])
            if not 1 <= count <= 123 or byte_count != 2 * count or len(pdu) != 6 + byte_count:
                raise ModbusError(0x03)
            store.write_registers(address, list(struct.unpack(f">{count}H", pdu[6:])))
            return bytes(pdu[:5])

        if fc == 0x16:
            if len(pdu) != 7:
                raise ModbusError(0x03)
            address, and_mask, or_mask = struct.unpack(">HHH", pdu[1:7])
            store.mask_write_register(address, and_mask, or_mask)
            return bytes(pdu)

        if fc == 0x17:
            if len(pdu) < 10:
                raise ModbusError(0x03)
            r_addr, r_count, w_addr, w_count, byte_count = struct.unpack(">HHHHB", pdu[1:10])
            if (not 1 <= r_count <= 125 or not 1 <= w_count <= 121
                    or byte_count != 2 * w_count or len(pdu) != 10 + byte_count):
                raise ModbusError(0x03)
            with store.lock: # zapis wykonywany przed odczytem (zgodnie ze specyfikacją)
                store._check("HR", r_addr, r_count)
                store.write_registers(w_addr, list(struct.unpack(f">{w_count}H", pdu[10:])))
                regs = store.read_registers("HR", r_addr, r_count)
            return bytes([fc, 2 * r_count]) + struct.pack(f">{r_count}H", *regs)

        raise ModbusError(0x01)
    except IgnoreRequest:
        return None
    except ModbusError as e:
        return bytes([fc | 0x80, e.code])
    except Exception:
        return bytes([fc | 0x80, 0x04])


def _short_list(values, limit=16):
    text = ", ".join(str(v) for v in values[:limit])
    return f"[{text}{', ...' if len(values) > limit else ''}]"

def describe_pdu(pdu, is_request):
    """Czytelny opis PDU do okna logów."""
    if not pdu:
        return "Empty PDU"
    fc = pdu[0]
    if fc & 0x80:
        code = pdu[1] if len(pdu) > 1 else 0
        return (f"EXCEPTION FC{fc & 0x7F:02X} ({FUNCTION_NAMES.get(fc & 0x7F, 'Unknown')}) -> "
                f"code {code:02X} {EXCEPTION_NAMES.get(code, 'Unknown')}")
    text = f"FC{fc:02X} {FUNCTION_NAMES.get(fc, 'Unknown Function')}"
    try:
        if is_request:
            if fc in (0x01, 0x02, 0x03, 0x04):
                address, count = struct.unpack(">HH", pdu[1:5])
                text += f" | addr={address} (0x{address:04X}) qty={count}"
            elif fc == 0x05:
                address, value = struct.unpack(">HH", pdu[1:5])
                state = {0xFF00: "ON", 0x0000: "OFF"}.get(value, f"INVALID 0x{value:04X}")
                text += f" | addr={address} (0x{address:04X}) value={state}"
            elif fc == 0x06:
                address, value = struct.unpack(">HH", pdu[1:5])
                text += f" | addr={address} (0x{address:04X}) value={value} (0x{value:04X})"
            elif fc == 0x0F:
                address, count, byte_count = struct.unpack(">HHB", pdu[1:6])
                bits = [int(b) for b in unpack_bits(pdu[6:6 + byte_count], count)]
                text += f" | addr={address} (0x{address:04X}) qty={count} values={_short_list(bits, 32)}"
            elif fc == 0x10:
                address, count, byte_count = struct.unpack(">HHB", pdu[1:6])
                values = list(struct.unpack(f">{byte_count // 2}H", pdu[6:6 + byte_count]))
                text += f" | addr={address} (0x{address:04X}) qty={count} values={_short_list(values)}"
            elif fc == 0x16:
                address, and_mask, or_mask = struct.unpack(">HHH", pdu[1:7])
                text += f" | addr={address} (0x{address:04X}) AND=0x{and_mask:04X} OR=0x{or_mask:04X}"
            elif fc == 0x17:
                r_addr, r_count, w_addr, w_count, byte_count = struct.unpack(">HHHHB", pdu[1:10])
                values = list(struct.unpack(f">{byte_count // 2}H", pdu[10:10 + byte_count]))
                text += (f" | read addr={r_addr} qty={r_count}, write addr={w_addr} qty={w_count} "
                         f"values={_short_list(values)}")
        else:
            if fc in (0x01, 0x02):
                byte_count = pdu[1]
                bits = [int(b) for b in unpack_bits(pdu[2:2 + byte_count], byte_count * 8)]
                text += f" | {byte_count} bytes, bits={_short_list(bits, 32)}"
            elif fc in (0x03, 0x04, 0x17):
                byte_count = pdu[1]
                values = list(struct.unpack(f">{byte_count // 2}H", pdu[2:2 + byte_count]))
                text += f" | {byte_count} bytes, values={_short_list(values)}"
            elif fc in (0x05, 0x06, 0x0F, 0x10):
                address, value = struct.unpack(">HH", pdu[1:5])
                label = "qty" if fc in (0x0F, 0x10) else "value"
                text += f" | addr={address} (0x{address:04X}) {label}={value} (echo)"
            elif fc == 0x16:
                text += " | (echo)"
    except (struct.error, IndexError):
        text += " | (malformed)"
    return text


# --- Serwery (TCP / RTU) ---

class SlaveServerBase:
    def __init__(self, store, log, respond_all=False, delay_ms=0):
        self.store = store
        self.log = log # log(kind, channel, data, text) - wywoływane z wątków roboczych
        self.respond_all = respond_all # nieznany Unit ID obsługuje urządzenie domyślne
        self.delay_ms = delay_ms
        self.running = False
        self.thread = None
        self.stats_lock = threading.Lock()
        self.stats = {"requests": 0, "responses": 0, "exceptions": 0, "errors": 0, "ignored": 0, "clients": 0}

    def count(self, key, delta=1):
        with self.stats_lock:
            self.stats[key] += delta

    def get_stats(self):
        with self.stats_lock:
            return dict(self.stats)

    def is_alive(self):
        return self.thread is not None and self.thread.is_alive()

    def handle_request(self, unit, pdu, channel, broadcast_allowed):
        """Zwraca PDU odpowiedzi lub None, jeśli odpowiedź nie powinna zostać wysłana."""
        self.count("requests")
        if not pdu:
            self.count("errors")
            self.log("ERROR", channel, b"", "Empty PDU - ignored")
            return None
        devices = self.store.device_ids()
        if broadcast_allowed and unit == 0: # broadcast - wykonują wszystkie urządzenia, bez odpowiedzi
            for slave in devices:
                process_pdu(self.store.device(slave), pdu)
            self.log("INFO", channel, b"", f"Broadcast (Unit ID 0) processed by slave(s) {', '.join(map(str, devices))}"
                     " - no response sent")
            return None
        if unit in devices:
            slave = unit
        elif self.respond_all:
            slave = self.store.default_slave
        else:
            self.count("ignored")
            self.log("INFO", channel, b"", f"Unit ID {unit} - no such device (simulated: "
                     f"{', '.join(map(str, devices))}) - ignored")
            return None
        response = process_pdu(self.store.device(slave), pdu)
        if response is None:
            self.count("ignored")
            self.log("INFO", channel, b"", "Request refers to undefined registers - ignored (no response)")
            return None
        if response[0] & 0x80:
            self.count("exceptions")
        if self.delay_ms > 0:
            time.sleep(self.delay_ms / 1000.0)
        self.count("responses")
        return response


class TcpSlaveServer(SlaveServerBase):
    def __init__(self, store, log, host, port, **kwargs):
        super().__init__(store, log, **kwargs)
        self.host = host
        self.port = port
        self.sock = None
        self.clients = set()
        self.clients_lock = threading.Lock()

    def describe(self):
        return f"TCP {self.host}:{self.port}"

    def start(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.sock.bind((self.host, self.port))
            self.sock.listen(16)
        except OSError:
            self.sock.close()
            raise
        self.sock.settimeout(0.3)
        self.running = True
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()
        self.log("INFO", "TCP", b"", f"Listening on {self.host}:{self.port}")

    def stop(self):
        self.running = False
        with self.clients_lock:
            for conn in list(self.clients):
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                conn.close()
        if self.thread:
            self.thread.join(2.0)
        if self.sock:
            self.sock.close()
        self.log("INFO", "TCP", b"", "Server stopped")

    def _accept_loop(self):
        while self.running:
            try:
                conn, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError as e:
                if self.running:
                    self.log("ERROR", "TCP", b"", f"Accept error: {e}")
                break
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.clients_lock:
                self.clients.add(conn)
            threading.Thread(target=self._client_loop, args=(conn, addr), daemon=True).start()

    def _client_loop(self, conn, addr):
        channel = f"{addr[0]}:{addr[1]}"
        self.count("clients")
        self.log("INFO", channel, b"", "Client connected")
        conn.settimeout(0.3)
        buf = b""
        try:
            while self.running:
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= 7:
                    tid, pid, length, uid = struct.unpack(">HHHB", buf[:7])
                    if not 2 <= length <= 254:
                        self.count("errors")
                        self.log("ERROR", channel, buf, f"Invalid MBAP length field ({length}) - buffer discarded")
                        buf = b""
                        break
                    total = 6 + length
                    if len(buf) < total:
                        break
                    adu, buf = buf[:total], buf[total:]
                    pdu = adu[7:]
                    mbap = f"TID={tid} PID={pid} LEN={length} UID={uid}"
                    self.log("RX", channel, adu, f"{mbap} | {describe_pdu(pdu, True)}")
                    if pid != 0:
                        self.count("errors")
                        self.log("ERROR", channel, b"", f"Protocol ID {pid} is not Modbus (0) - ignored")
                        continue
                    response = self.handle_request(uid, pdu, channel, broadcast_allowed=False)
                    if response is None:
                        continue
                    out = struct.pack(">HHHB", tid, 0, len(response) + 1, uid) + response
                    conn.sendall(out)
                    self.log("TX", channel, out, f"TID={tid} PID=0 LEN={len(response) + 1} UID={uid} | {describe_pdu(response, False)}")
        except OSError as e:
            if self.running:
                self.log("ERROR", channel, b"", f"Connection error: {e}")
        finally:
            with self.clients_lock:
                self.clients.discard(conn)
            conn.close()
            self.count("clients", -1)
            self.log("INFO", channel, b"", "Client disconnected")


class RtuSlaveServer(SlaveServerBase):
    def __init__(self, store, log, port, baudrate, parity, bytesize, stopbits, **kwargs):
        super().__init__(store, log, **kwargs)
        self.port = port
        self.baudrate = baudrate
        self.parity = parity
        self.bytesize = bytesize
        self.stopbits = stopbits
        self.ser = None
        # Czas 3.5 znaku (dla > 19200 bps stała 1.75 ms wg specyfikacji).
        bits_per_char = 1 + bytesize + (0 if parity == "N" else 1) + stopbits
        self.t35 = 3.5 * bits_per_char / baudrate if baudrate <= 19200 else 0.00175
        # Cisza kończąca niepełną/nieznaną ramkę - z zapasem na opóźnienia konwerterów USB-RS485.
        self.silence = max(self.t35, 0.03)

    def describe(self):
        return f"RTU {self.port} {self.baudrate} {self.bytesize}{self.parity}{self.stopbits}"

    def start(self):
        self.ser = serial.Serial(
            port=self.port, baudrate=self.baudrate, parity=self.parity,
            bytesize=self.bytesize, stopbits=self.stopbits, timeout=0.005
        )
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        self.log("INFO", self.port, b"", f"Port opened: {self.describe()} (t3.5 = {self.t35 * 1000:.2f} ms)")

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(2.0)
        if self.ser:
            self.ser.close()
        self.log("INFO", self.port, b"", "Port closed")

    def _loop(self):
        buf = bytearray()
        last_rx = 0.0
        while self.running:
            try:
                waiting = self.ser.in_waiting
                chunk = self.ser.read(waiting if waiting else 1)
            except (serial.SerialException, OSError) as e:
                self.count("errors")
                self.log("ERROR", self.port, b"", f"Serial port error: {e}")
                break
            now = time.perf_counter()
            if chunk:
                buf += chunk
                last_rx = now
                self._parse(buf, final=False)
            elif buf and now - last_rx >= self.silence:
                self._parse(buf, final=True)

    def _find_frame(self, buf):
        """Szuka poprawnej ramki od przesunięcia > 0 (resynchronizacja po śmieciach na linii)."""
        for i in range(1, len(buf) - 3):
            n = rtu_request_length(buf[i:])
            if n is not None and len(buf) - i >= n and crc_ok(buf[i:i + n]):
                return i
        return None

    def _parse(self, buf, final):
        while buf:
            n = rtu_request_length(buf)
            if n is not None and len(buf) >= n and crc_ok(buf[:n]):
                frame = bytes(buf[:n])
                del buf[:n]
                self._handle_frame(frame)
                continue
            if n is None or len(buf) >= n: # na początku bufora nie ma poprawnej ramki - resynchronizacja
                idx = self._find_frame(buf)
                if idx is not None:
                    self.count("errors")
                    self.log("ERROR", self.port, bytes(buf[:idx]), "Discarded bytes before valid frame")
                    del buf[:idx]
                    continue
            if final:
                if crc_ok(buf): # np. nieznany kod funkcji - ramka zakończona ciszą na linii
                    self._handle_frame(bytes(buf))
                else:
                    self.count("errors")
                    self.log("ERROR", self.port, bytes(buf), "Invalid frame (CRC error or incomplete frame)")
                buf.clear()
            break
        if len(buf) > 512:
            self.count("errors")
            self.log("ERROR", self.port, bytes(buf), "Receive buffer overflow - discarded")
            buf.clear()

    def _handle_frame(self, frame):
        uid = frame[0]
        pdu = frame[1:-2]
        self.log("RX", self.port, frame, f"UID={uid} | {describe_pdu(pdu, True)}")
        response = self.handle_request(uid, pdu, self.port, broadcast_allowed=True)
        if response is None:
            return
        out = bytes([uid]) + response
        out += crc16(out).to_bytes(2, "little")
        try:
            self.ser.write(out)
        except (serial.SerialException, OSError) as e:
            self.count("errors")
            self.log("ERROR", self.port, b"", f"Write error: {e}")
            return
        self.log("TX", self.port, out, f"UID={uid} | {describe_pdu(response, False)}")


# --- GUI ---

# --- Motyw (ciemny jak w pymms; niebieski kolor wiodący odróżnia pymss od zielonego pymms) ---

C_BG = "#14161b"
C_PANEL = "#1b1e24"
C_PANEL2 = "#21252c"
C_BORDER = "#2b3039"
C_TEXT = "#d8dbe2"
C_MUTED = "#8b919d"
C_DIM = "#5b616d"
ACCENT = "#3D8BFD"        # niebieski kolor wiodący
ACCENT_HOVER = "#5C9DFD"
ACCENT_INK = "#ffffff"    # tekst na niebieskim tle
C_SEL = "#1a2b47"         # zaznaczenie (ciemny granat)
C_CHECKED = "#1b2a44"     # wciśnięty przycisk
C_CHECKED_TEXT = "#cfe0ff"
STATUS_RED = "#ff5f5f"    # kolory komunikatów
STATUS_ORANGE = "#f2b43c"
C_BLUE = "#79b8ff"
C_GREEN = "#4cc38a"
STATUS_COLORS = {"red": STATUS_RED, "green": C_GREEN, "orange": STATUS_ORANGE}
WRITE_HIGHLIGHT = QColor(242, 180, 60, 70)   # rejestry zapisane niedawno przez mastera

ACCENT_STYLESHEET = f"""
* {{ font-family: "Segoe UI"; font-size: 9pt; color: {C_TEXT}; }}
QMainWindow, QWidget#central, QDialog {{ background: {C_BG}; }}
QFrame#topbar, QFrame#toolbar, QFrame#panelbar {{ background: {C_PANEL}; border-bottom: 1px solid {C_BORDER}; }}
QFrame#sidebar {{ background: {C_PANEL}; border-right: 1px solid {C_BORDER}; }}
QFrame#card {{ background: {C_PANEL2}; border: 1px solid {C_BORDER}; border-radius: 8px; }}
QLabel#sectionTitle {{ color: {C_MUTED}; font-size: 8pt; font-weight: 600; letter-spacing: 1px; }}
QLabel#appTitle {{ font-size: 11pt; font-weight: 600; }}
QLabel#appSubtitle {{ color: {C_DIM}; }}
QLabel#fieldLabel {{ color: {C_MUTED}; }}
QLabel#statusDot {{ font-size: 12pt; }}
QLabel#cardValue {{ font-size: 13pt; font-weight: 600; }}
QLabel#cardLabel {{ color: {C_MUTED}; font-size: 8pt; }}
QLabel#hint {{ color: {C_DIM}; }}

QComboBox, QLineEdit, QSpinBox {{
    background: {C_PANEL2}; border: 1px solid {C_BORDER}; border-radius: 6px;
    padding: 4px 8px; selection-background-color: {ACCENT}; selection-color: {ACCENT_INK};
}}
QComboBox:hover, QLineEdit:hover, QSpinBox:hover {{ border-color: #3a404b; }}
QComboBox:focus, QLineEdit:focus, QSpinBox:focus {{ border-color: {ACCENT}; }}
QComboBox:disabled, QLineEdit:disabled, QSpinBox:disabled {{ color: {C_DIM}; background: {C_PANEL}; }}
QComboBox::drop-down {{ border: none; width: 18px; }}
QComboBox QAbstractItemView {{
    background: {C_PANEL2}; border: 1px solid {C_BORDER}; selection-background-color: {C_SEL}; outline: 0;
}}
QSpinBox {{ padding-right: 18px; }}
QSpinBox::up-button, QSpinBox::down-button {{ width: 16px; border: none; background: transparent; }}
QSpinBox::up-button {{ subcontrol-position: top right; margin-top: 2px; }}
QSpinBox::down-button {{ subcontrol-position: bottom right; margin-bottom: 2px; }}
QSpinBox::up-button:hover, QSpinBox::down-button:hover {{ background: #2a2f38; border-radius: 3px; }}

QPushButton, QToolButton {{
    background: {C_PANEL2}; border: 1px solid {C_BORDER}; border-radius: 6px; padding: 5px 10px;
}}
QPushButton:hover, QToolButton:hover {{ background: #2a2f38; border-color: #3a404b; }}
QPushButton:pressed, QToolButton:pressed {{ background: #323843; }}
QPushButton:checked, QToolButton:checked {{ background: {C_CHECKED}; border-color: {ACCENT}; color: {C_CHECKED_TEXT}; }}
QPushButton:disabled, QToolButton:disabled {{ color: {C_DIM}; }}
QPushButton#primary {{ background: {ACCENT}; border-color: {ACCENT}; color: {ACCENT_INK}; font-weight: 600; padding: 5px 16px; }}
QPushButton#primary:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#primary:disabled {{ background: #22324d; border-color: #22324d; color: #6f84a6; }}
QPushButton#danger {{ background: #3a2026; border-color: #6b2b35; color: #ffb3b3; font-weight: 600; padding: 5px 16px; }}
QPushButton#danger:hover {{ background: #4a2830; }}
QPushButton#segmentLeft {{ border-top-right-radius: 0; border-bottom-right-radius: 0; padding: 5px 12px; }}
QPushButton#segmentRight {{ border-top-left-radius: 0; border-bottom-left-radius: 0; padding: 5px 12px; margin-left: -1px; }}
QPushButton#segmentLeft:checked, QPushButton#segmentRight:checked {{ background: {C_CHECKED}; border-color: {ACCENT}; color: {ACCENT}; font-weight: 600; }}

QTableWidget, QTableView {{
    background: {C_BG}; alternate-background-color: #171a1f; border: none;
    gridline-color: transparent; selection-background-color: {C_SEL}; selection-color: {C_TEXT}; outline: 0;
}}
QHeaderView::section {{
    background: {C_PANEL}; color: {C_MUTED}; border: none; border-bottom: 1px solid {C_BORDER};
    border-right: 1px solid {C_BORDER}; padding: 4px 8px; font-size: 8pt; font-weight: 600;
}}
QTableCornerButton::section {{ background: {C_PANEL}; border: none; }}
QPlainTextEdit {{ background: {C_BG}; border: none; selection-background-color: {ACCENT}; selection-color: {ACCENT_INK}; }}
QCheckBox {{ spacing: 6px; }}
QCheckBox::indicator {{ width: 14px; height: 14px; border: 1px solid #3a404b; border-radius: 4px; background: {C_PANEL2}; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
QSplitter::handle {{ background: {C_BORDER}; }}
QSplitter::handle:horizontal {{ width: 1px; }}
QSplitter::handle:vertical {{ height: 1px; }}
QStatusBar {{ background: {C_PANEL}; border-top: 1px solid {C_BORDER}; color: {C_MUTED}; }}
QStatusBar QLabel {{ color: {C_MUTED}; padding: 0 8px; }}
QStatusBar::item {{ border: none; }}
QMenu {{ background: {C_PANEL2}; border: 1px solid {C_BORDER}; padding: 4px; }}
QMenu::item {{ padding: 6px 20px 6px 10px; border-radius: 4px; }}
QMenu::item:selected {{ background: {C_SEL}; }}
QMenu::item:disabled {{ color: {C_DIM}; }}
QMenu::separator {{ height: 1px; background: {C_BORDER}; margin: 4px 6px; }}
QScrollBar:vertical {{ background: transparent; width: 11px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #343a45; border-radius: 4px; min-height: 30px; margin: 2px; }}
QScrollBar::handle:vertical:hover {{ background: #454c59; }}
QScrollBar:horizontal {{ background: transparent; height: 11px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: #343a45; border-radius: 4px; min-width: 30px; margin: 2px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QToolTip {{ background: {C_PANEL2}; color: {C_TEXT}; border: 1px solid {C_BORDER}; padding: 4px; }}
QMessageBox QLabel {{ color: {C_TEXT}; }}
"""


def rgba(hex_color, alpha):
    c = QColor(hex_color)
    return f"rgba({c.red()},{c.green()},{c.blue()},{alpha})"


def pill_style(color):
    """Styl przełącznika-'pigułki' (filtry logu) w danym kolorze."""
    return (f"QPushButton {{ border-radius: 12px; padding: 3px 12px; color: {C_DIM};"
            f" background: transparent; border: 1px solid {C_BORDER}; }}"
            f"QPushButton:hover {{ border-color: {rgba(color, 0.6)}; }}"
            f"QPushButton:checked {{ color: {color}; background: {rgba(color, 0.13)}; border-color: {rgba(color, 0.55)}; }}")


def apply_theme(app):
    """Ciemna paleta Fusion + arkusz stylów aplikacji."""
    app.setStyle("Fusion")
    pal = QPalette()
    for role, col in (
        (QPalette.ColorRole.Window, C_BG), (QPalette.ColorRole.Base, C_BG),
        (QPalette.ColorRole.AlternateBase, "#171a1f"), (QPalette.ColorRole.Button, C_PANEL2),
        (QPalette.ColorRole.Text, C_TEXT), (QPalette.ColorRole.WindowText, C_TEXT),
        (QPalette.ColorRole.ButtonText, C_TEXT), (QPalette.ColorRole.Highlight, C_SEL),
        (QPalette.ColorRole.HighlightedText, C_TEXT), (QPalette.ColorRole.ToolTipBase, C_PANEL2),
        (QPalette.ColorRole.ToolTipText, C_TEXT), (QPalette.ColorRole.PlaceholderText, C_DIM),
    ):
        pal.setColor(role, QColor(col))
    app.setPalette(pal)
    app.setStyleSheet(ACCENT_STYLESHEET + theme_images_qss()
                      + f'QTableWidget, QPlainTextEdit {{ font-family: "{mono_family()}"; }}')


def theme_images_qss():
    """Strzałki list/pól liczbowych i znacznik checkboxa - QSS przyjmuje tylko pliki, więc są rysowane do katalogu tymczasowego."""
    folder = os.path.join(tempfile.gettempdir(), "pymss_theme")
    os.makedirs(folder, exist_ok=True)

    def draw(name, color, painter_fn, w=10, h=10):
        path = os.path.join(folder, name)
        pm = QPixmap(w * 2, h * 2)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.scale(2, 2)
        painter_fn(p, QColor(color))
        p.end()
        pm.save(path)
        return path.replace("\\", "/")

    def arrow(up):
        def fn(p, color):
            pen = QPen(color, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            if up:
                p.drawPolyline(QPolygonF([QPointF(2, 6.5), QPointF(5, 3.5), QPointF(8, 6.5)]))
            else:
                p.drawPolyline(QPolygonF([QPointF(2, 3.5), QPointF(5, 6.5), QPointF(8, 3.5)]))
        return fn

    def check(p, color):
        pen = QPen(color, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.drawPolyline(QPolygonF([QPointF(2.5, 5.2), QPointF(4.4, 7.2), QPointF(7.8, 3)]))

    up, down = draw("up.png", C_MUTED, arrow(True)), draw("down.png", C_MUTED, arrow(False))
    up_dis, down_dis = draw("up_dis.png", C_DIM, arrow(True)), draw("down_dis.png", C_DIM, arrow(False))
    tick = draw("check.png", ACCENT_INK, check)
    return f"""
QSpinBox::up-arrow {{ image: url({up}); width: 10px; height: 10px; }}
QSpinBox::down-arrow {{ image: url({down}); width: 10px; height: 10px; }}
QSpinBox::up-arrow:disabled {{ image: url({up_dis}); }}
QSpinBox::down-arrow:disabled {{ image: url({down_dis}); }}
QComboBox::down-arrow {{ image: url({down}); width: 10px; height: 10px; margin-right: 6px; }}
QComboBox::down-arrow:disabled {{ image: url({down_dis}); }}
QCheckBox::indicator:checked {{ image: url({tick}); }}
"""


_ICON_FONT = None

def icon(glyph, color=C_TEXT, size=16):
    """Ikona z fontu Segoe Fluent Icons / Segoe MDL2 Assets (Windows 10/11)."""
    global _ICON_FONT
    if _ICON_FONT is None:
        families = QFontDatabase.families()
        _ICON_FONT = next((f for f in ("Segoe Fluent Icons", "Segoe MDL2 Assets") if f in families), "")
    if not _ICON_FONT:
        return QIcon()
    result = QIcon()
    for scale in (1, 2):
        pm = QPixmap(size * scale, size * scale)
        pm.setDevicePixelRatio(scale)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        f = QFont(_ICON_FONT)
        f.setPixelSize(int(size * 0.8))
        p.setFont(f)
        p.setPen(QColor(color))
        p.drawText(QRect(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, glyph)
        p.end()
        result.addPixmap(pm)
    return result

G_REFRESH, G_PLAY, G_STOP, G_DELETE, G_SAVE = "", "", "", "", ""
G_DOWN, G_LIST, G_PAUSE, G_ADD, G_EDIT = "", "", "", "", ""
G_OPEN, G_SHUFFLE, G_CLEAR = "", "", ""


def mono_family():
    families = QFontDatabase.families()
    return next((f for f in ("Cascadia Mono", "Cascadia Code", "JetBrains Mono", "Consolas") if f in families), "Courier New")


def mono_font(pt=9.5):
    f = QFont(mono_family())
    f.setPointSizeF(pt)
    f.setStyleHint(QFont.StyleHint.Monospace)
    return f


def repolish(widget):
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class LogBus(QObject):
    """Przekazuje wpisy logu z wątków serwera do wątku GUI (połączenie kolejkowane)."""
    entry = pyqtSignal(object)

    def log(self, kind, channel, data=b"", text=""):
        self.entry.emit((datetime.now(), kind, channel, bytes(data), text))


class LogPanel(QWidget):
    """Panel logu transmisji (surowe ramki HEX + dekodowanie), zadokowany pod tabelą rejestrów."""
    COLORS = {"RX": C_BLUE, "TX": C_GREEN, "INFO": C_MUTED, "ERROR": STATUS_RED}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.entry_count = 0
        self.dropped_count = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        bar = QFrame(objectName="panelbar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(14, 6, 14, 6)
        bl.setSpacing(6)
        bl.addWidget(QLabel("TRANSMISSION LOG", objectName="sectionTitle"))
        bl.addSpacing(10)
        self.show_rx_cb = self._pill("RX", self.COLORS["RX"], "Requests received from the master")
        self.show_tx_cb = self._pill("TX", self.COLORS["TX"], "Responses sent by pymss")
        self.show_info_cb = self._pill("Info", self.COLORS["INFO"], "Server and client events")
        self.show_errors_cb = self._pill("Errors", self.COLORS["ERROR"], "CRC errors, discarded frames, port errors")
        for b in (self.show_rx_cb, self.show_tx_cb, self.show_info_cb, self.show_errors_cb):
            bl.addWidget(b)
        bl.addSpacing(10)
        self.decode_cb = QPushButton("Decode", checkable=True, checked=True, toolTip="Decode frames (function, address, values)")
        bl.addWidget(self.decode_cb)
        self.autoscroll_cb = QPushButton("Follow", checkable=True, checked=True, icon=icon(G_DOWN),
                                         toolTip="Scroll to the newest entries automatically")
        bl.addWidget(self.autoscroll_cb)
        self.pause_cb = QPushButton("Pause", checkable=True, icon=icon(G_PAUSE), toolTip="Stop adding new entries")
        bl.addWidget(self.pause_cb)
        bl.addStretch(1)
        self.info_label = QLabel(objectName="hint")
        bl.addWidget(self.info_label)
        bl.addSpacing(6)
        bl.addWidget(QLabel("Max lines", objectName="fieldLabel"))
        self.max_lines_sb = QSpinBox()
        self.max_lines_sb.setRange(100, 1000000)
        self.max_lines_sb.setSingleStep(1000)
        self.max_lines_sb.setValue(20000)
        self.max_lines_sb.valueChanged.connect(lambda v: self.text.setMaximumBlockCount(v))
        bl.addWidget(self.max_lines_sb)
        self.clear_btn = QPushButton("Clear", icon=icon(G_DELETE))
        self.clear_btn.clicked.connect(self.clear)
        bl.addWidget(self.clear_btn)
        self.save_btn = QPushButton("Save", icon=icon(G_SAVE), toolTip="Save the log to a text file")
        self.save_btn.clicked.connect(self.save)
        bl.addWidget(self.save_btn)
        layout.addWidget(bar)

        self.text = QPlainTextEdit(readOnly=True)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text.setMaximumBlockCount(self.max_lines_sb.value())
        self.text.setFont(mono_font(9))
        self.text.setPlaceholderText("Frames received and sent by pymss appear here")
        layout.addWidget(self.text)
        self.update_info()

        self.formats = {}
        for kind, color in self.COLORS.items():
            fmt = QTextCharFormat()
            fmt.setForeground(QColor(color))
            self.formats[kind] = fmt
        self.decode_format = QTextCharFormat()
        self.decode_format.setForeground(QColor(C_MUTED))
        self.time_format = QTextCharFormat()
        self.time_format.setForeground(QColor(C_DIM))

    @staticmethod
    def _pill(text, color, tooltip):
        b = QPushButton(text, checkable=True, checked=True, toolTip=tooltip)
        b.setStyleSheet(pill_style(color))
        return b

    def update_info(self):
        text = f"{self.entry_count:,} entries".replace(",", " ")
        if self.dropped_count:
            text += f"  ·  {self.dropped_count} skipped while paused"
        self.info_label.setText(text)

    def add_entry(self, entry):
        timestamp, kind, channel, data, text = entry
        if self.pause_cb.isChecked():
            self.dropped_count += 1
            self.update_info()
            return
        visible = {"RX": self.show_rx_cb, "TX": self.show_tx_cb,
                   "INFO": self.show_info_cb, "ERROR": self.show_errors_cb}[kind].isChecked()
        if not visible:
            return

        cursor = QTextCursor(self.text.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if not self.text.document().isEmpty():
            cursor.insertBlock()
        cursor.insertText(f"{timestamp:%H:%M:%S}.{timestamp.microsecond // 1000:03d}  ", self.time_format)
        line = f"{kind:<5} [{channel}]"
        if data:
            line += f"  ({len(data):>3} B)  {to_hex(data)}"
            cursor.insertText(line, self.formats[kind])
            if self.decode_cb.isChecked() and text:
                cursor.insertBlock()
                cursor.insertText(f"{'':<20}-> {text}", self.decode_format) # dekodowanie w osobnej, wciętej linii
        else:
            cursor.insertText(f"{line}  {text}", self.formats[kind])
        if self.autoscroll_cb.isChecked():
            bar = self.text.verticalScrollBar()
            bar.setValue(bar.maximum())
        self.entry_count += 1
        self.update_info()

    def clear(self):
        self.text.clear()
        self.entry_count = 0
        self.dropped_count = 0
        self.update_info()

    def save(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Transmission Log", f"pymss_log_{datetime.now():%Y%m%d_%H%M%S}.txt",
            "Text files (*.txt *.log);;All files (*)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.text.toPlainText())
        except OSError as e:
            QMessageBox.critical(self, "Save Error", f"Cannot save log file: {e}")


class ModbusValueEditor(QDialog):
    """Dialog to edit register value."""
    def __init__(self, definition, current_value, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Edit Slave {definition.slave_id} {TABLES[definition.table]} {definition.address}")
        self.setModal(True)
        self.definition = definition
        self.new_value = None

        layout = QVBoxLayout()
        layout.addWidget(QLabel(f"Address: {definition.address} (0x{definition.address:04X})"))
        dtype_label = "BOOL" if definition.dtype == "BOOL" else DATA_TYPES[definition.dtype][0]
        layout.addWidget(QLabel(f"Data Type: {dtype_label}"))
        if definition.count > 1:
            layout.addWidget(QLabel(f"Byte Order: {BYTE_ORDERS[definition.order]}"))

        if definition.dtype == "BOOL":
            self.input_value = QComboBox()
            self.input_value.addItems(["True", "False"])
            self.input_value.setCurrentIndex(0 if current_value else 1)
        else:
            self.input_value = QLineEdit(format_value(definition.dtype, current_value))
            self.input_value.setPlaceholderText("Enter new value")
            self.input_value.selectAll()
        layout.addWidget(self.input_value)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            Qt.Orientation.Horizontal, self
        )
        buttons.accepted.connect(self.accept_value)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.setLayout(layout)

    def accept_value(self):
        try:
            d = self.definition
            if d.dtype == "BOOL":
                self.new_value = self.input_value.currentText() == "True"
            else:
                self.new_value = parse_value(d.dtype, self.input_value.text())
                value_to_registers(d.dtype, d.order, self.new_value) # sprawdzenie zakresu
            self.accept()
        except ValueError as e:
            QMessageBox.warning(self, "Error", f"Enter a valid value for the selected data type. {e}")


class RegisterDefDialog(QDialog):
    """Dialog dodawania (wielu) lub edycji definicji rejestru."""
    def __init__(self, parent=None, definition=None, value=None, default_slave=1, default_table="HR",
                 default_address=0, next_free_address=None):
        super().__init__(parent)
        self.edit_mode = definition is not None
        self.next_free_address = next_free_address # (slave, tabela) -> pierwszy wolny adres (tryb dodawania)
        self.setWindowTitle("Edit Register Definition" if self.edit_mode else "Add Registers")
        self.setModal(True)
        self.result_data = None

        form = QFormLayout()
        self.slave_sb = QSpinBox()
        self.slave_sb.setRange(1, 247) # Modbus slave ID range
        self.slave_sb.setValue(definition.slave_id if self.edit_mode else default_slave)
        form.addRow("Slave ID:", self.slave_sb)

        self.table_cb = QComboBox()
        for code, label in TABLES.items():
            self.table_cb.addItem(label, code)
        form.addRow("Table:", self.table_cb)

        self.address_sb = QSpinBox()
        self.address_sb.setRange(0, 65535)
        form.addRow("Start Address:" if not self.edit_mode else "Address:", self.address_sb)

        self.count_sb = QSpinBox()
        self.count_sb.setRange(1, 10000)
        self.count_sb.setValue(1)
        if not self.edit_mode:
            form.addRow("Quantity (items):", self.count_sb)

        self.dtype_cb = QComboBox()
        form.addRow("Data Type:", self.dtype_cb)

        self.order_cb = QComboBox()
        for code, label in BYTE_ORDERS.items():
            self.order_cb.addItem(label, code)
        form.addRow("Byte Order:", self.order_cb)

        self.value_le = QLineEdit("0")
        self.value_le.setPlaceholderText("Number, 0x hex, or True/False for bits")
        form.addRow("Value:", self.value_le)

        self.desc_le = QLineEdit()
        form.addRow("Description:", self.desc_le)

        self.table_cb.currentIndexChanged.connect(self.on_table_changed)
        self.dtype_cb.currentIndexChanged.connect(self.on_dtype_changed)

        table = definition.table if self.edit_mode else default_table
        self.table_cb.setCurrentIndex(TABLE_ORDER.index(table))
        self.on_table_changed()
        if self.edit_mode:
            self.address_sb.setValue(definition.address)
            self.dtype_cb.setCurrentIndex(max(0, self.dtype_cb.findData(definition.dtype)))
            self.order_cb.setCurrentIndex(max(0, self.order_cb.findData(definition.order)))
            self.value_le.setText(format_value(definition.dtype, value))
            self.desc_le.setText(definition.description)
        else:
            self.address_sb.setValue(default_address)
            self.slave_sb.valueChanged.connect(self.suggest_address)
            self.table_cb.currentIndexChanged.connect(self.suggest_address)
        self.on_dtype_changed()

        layout = QVBoxLayout()
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            Qt.Orientation.Horizontal, self
        )
        buttons.accepted.connect(self.accept_values)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.setLayout(layout)
        self.setMinimumWidth(380)

    def on_table_changed(self):
        previous = self.dtype_cb.currentData()
        self.dtype_cb.blockSignals(True)
        self.dtype_cb.clear()
        if self.table_cb.currentData() in BIT_TABLES:
            self.dtype_cb.addItem("BOOL (Boolean)", "BOOL")
            if self.value_le.text().strip() not in ("0", "1", "True", "False"):
                self.value_le.setText("False")
        else:
            for code, (label, _, _) in DATA_TYPES.items():
                self.dtype_cb.addItem(label, code)
            index = self.dtype_cb.findData(previous)
            self.dtype_cb.setCurrentIndex(index if index >= 0 else 0)
        self.dtype_cb.blockSignals(False)
        self.on_dtype_changed()

    def on_dtype_changed(self):
        dtype = self.dtype_cb.currentData()
        self.order_cb.setEnabled(dtype is not None and register_count(dtype) > 1)

    def suggest_address(self):
        """Po zmianie urządzenia/tabeli podpowiada pierwszy wolny adres."""
        if self.next_free_address:
            self.address_sb.setValue(self.next_free_address(self.slave_sb.value(), self.table_cb.currentData()))

    def accept_values(self):
        table = self.table_cb.currentData()
        dtype = self.dtype_cb.currentData()
        order = self.order_cb.currentData()
        try:
            value = parse_value(dtype, self.value_le.text())
            if dtype != "BOOL":
                value_to_registers(dtype, order, value) # sprawdzenie zakresu
        except ValueError as e:
            QMessageBox.warning(self, "Error", f"Invalid value: {e}")
            return
        self.result_data = {
            "slave_id": self.slave_sb.value(), "table": table, "address": self.address_sb.value(), "count": self.count_sb.value(),
            "dtype": dtype, "order": order, "value": value, "description": self.desc_le.text().strip(),
        }
        self.accept()


class RandomValueDialog(QDialog):
    """Konfiguracja generatora losowych wartości dla wybranych rejestrów (wspólna dla całego zaznaczenia)."""
    def __init__(self, defs, parent=None):
        super().__init__(parent)
        self.defs = defs
        self.configs = None # wynik: {RegisterDef: RandomConfig}
        self.setWindowTitle("Random Values")
        self.setModal(True)
        self.has_numbers = any(d.dtype != "BOOL" for d in defs)
        self.has_floats = any(d.dtype.startswith("FLOAT") for d in defs)

        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        types = sorted({d.dtype for d in defs})
        what = f"Slave {defs[0].slave_id} {TABLES[defs[0].table]} {defs[0].address} ({defs[0].dtype})" if len(defs) == 1 \
            else f"{len(defs)} registers ({', '.join(types)})"
        layout.addWidget(QLabel(what))
        has_bits = any(d.dtype == "BOOL" for d in defs)
        text = "The value is replaced with a random number from the range [min, max] at the given interval."             if self.has_numbers else "The bit gets a random True/False value at the given interval."
        if self.has_numbers and has_bits:
            text += " Bit registers (BOOL) get a random True/False."
        hint = QLabel(text, objectName="hint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        form = QFormLayout()
        cfg = next((d.random for d in defs if d.random), None)
        default_min, default_max = (cfg.minimum, cfg.maximum) if cfg else (0, 100)
        fmt = lambda v: f"{v:g}" if isinstance(v, float) else str(v)
        self.min_le = QLineEdit(fmt(default_min))
        self.max_le = QLineEdit(fmt(default_max))
        if self.has_numbers:
            form.addRow("Minimum:", self.min_le)
            form.addRow("Maximum:", self.max_le)
        self.decimals_sb = QSpinBox()
        self.decimals_sb.setRange(0, 6)
        self.decimals_sb.setValue(cfg.decimals if cfg else 2)
        self.decimals_sb.setToolTip("Rounding of FLOAT32 / FLOAT64 values")
        if self.has_floats:
            form.addRow("Decimals (float):", self.decimals_sb)
        self.interval_sb = QSpinBox()
        self.interval_sb.setRange(RANDOM_MIN_INTERVAL_MS, 3_600_000)
        self.interval_sb.setSingleStep(100)
        self.interval_sb.setSuffix(" ms")
        self.interval_sb.setValue(cfg.interval_ms if cfg else 1000)
        form.addRow("Change every:", self.interval_sb)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept_values)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.setMinimumWidth(380)

    def accept_values(self):
        configs = {}
        try:
            for d in self.defs:
                if d.dtype == "BOOL":
                    configs[d] = RandomConfig(False, True, self.interval_sb.value())
                    continue
                minimum = parse_value(d.dtype, self.min_le.text())
                maximum = parse_value(d.dtype, self.max_le.text())
                if minimum > maximum:
                    raise ValueError("Minimum must not be greater than maximum")
                for v in (minimum, maximum):
                    value_to_registers(d.dtype, d.order, v) # sprawdzenie zakresu typu
                configs[d] = RandomConfig(minimum, maximum, self.interval_sb.value(), self.decimals_sb.value())
        except ValueError as e:
            QMessageBox.warning(self, "Random Values", f"{e}\n\n({d.dtype}, address {d.address})")
            return
        self.configs = configs
        self.accept()


class ModbusSlaveApp(QMainWindow):
    # Wersja aplikacji, która będzie inkrementowana
    __version__ = "1.05"

    # Kolumny tabeli rejestrów
    COL_SLAVE, COL_TABLE, COL_ADDR, COL_ADDR_HEX, COL_TYPE, COL_ORDER, COL_RAW, COL_VALUE, COL_RANDOM, COL_DESC = range(10)
    HIGHLIGHT_SECONDS = 1.5 # Jak długo podświetlać rejestry zapisane przez mastera
    BAUD_RATES = ["1200", "2400", "4800", "9600", "19200", "38400", "57600", "115200"]

    def __init__(self):
        super().__init__()
        apply_theme(QApplication.instance())
        self.setWindowTitle(f"pymss (Python Modbus Slave Simulator) v{self.__version__}")
        self.resize(1280, 780)

        icon_path = resource_path("icon.png")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))

        self.store = DataStore()
        self.server = None
        self.connection_type = "RTU" # Default connection type
        self.visible_defs = [] # Definicje widoczne w tabeli (indeks = wiersz)
        self.highlighted_rows = set()
        self.random_due = {} # RegisterDef -> czas (monotonic) następnej losowej zmiany

        self.log_bus = LogBus()
        self.init_ui()
        self.log_bus.entry.connect(self.log_window.add_entry)
        self.update_server_buttons()

        # Odświeżanie wartości zmienionych przez mastera i statystyk
        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self.on_refresh_timer)
        self.refresh_timer.start(250)
        # Generator losowych wartości
        self.random_timer = QTimer(self)
        self.random_timer.timeout.connect(self.on_random_timer)
        self.random_timer.start(50)

    @staticmethod
    def _field(text):
        return QLabel(text, objectName="fieldLabel")

    @staticmethod
    def _spin(minimum, maximum, value, suffix="", width=None):
        sb = QSpinBox()
        sb.setRange(minimum, maximum)
        sb.setValue(value)
        if suffix:
            sb.setSuffix(suffix)
        if width:
            sb.setMinimumWidth(width)
        return sb

    def init_ui(self):
        """Initializes the user interface."""
        central = QWidget(objectName="central")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # --- Pasek połączenia ---
        top = QFrame(objectName="topbar")
        tl = QHBoxLayout(top)
        tl.setContentsMargins(14, 10, 14, 10)
        tl.setSpacing(8)
        logo = QLabel()
        logo.setPixmap(QIcon(resource_path("icon.png")).pixmap(26, 26))
        tl.addWidget(logo)
        title_box = QVBoxLayout()
        title_box.setSpacing(0)
        title_box.addWidget(QLabel("pymss", objectName="appTitle"))
        title_box.addWidget(QLabel("Modbus Slave", objectName="appSubtitle"))
        tl.addLayout(title_box)
        tl.addSpacing(16)

        self.rtu_btn = QPushButton("RTU", objectName="segmentLeft", checkable=True, checked=True,
                                   toolTip="Modbus RTU over a serial port")
        self.tcp_btn = QPushButton("TCP", objectName="segmentRight", checkable=True, toolTip="Modbus TCP/IP server")
        self.type_group = QButtonGroup(self)
        self.type_group.setExclusive(True)
        self.type_group.addButton(self.rtu_btn, 0)
        self.type_group.addButton(self.tcp_btn, 1)
        self.type_group.idClicked.connect(self.on_connection_type_changed)
        seg = QHBoxLayout()
        seg.setSpacing(0)
        seg.addWidget(self.rtu_btn)
        seg.addWidget(self.tcp_btn)
        tl.addLayout(seg)
        tl.addSpacing(6)

        # RTU Parameters
        self.rtu_params_widget = QWidget()
        rl = QHBoxLayout(self.rtu_params_widget)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(6)
        self.com_port_cb = QComboBox(minimumWidth=220, toolTip="Serial port")
        rl.addWidget(self.com_port_cb)
        self.refresh_ports_btn = QToolButton(icon=icon(G_REFRESH), toolTip="Refresh COM port list")
        self.refresh_ports_btn.clicked.connect(self.populate_com_ports)
        rl.addWidget(self.refresh_ports_btn)
        self.baud_rate_cb = QComboBox(editable=True, minimumWidth=90, toolTip="Baud rate [bps]")
        self.baud_rate_cb.addItems(self.BAUD_RATES)
        self.baud_rate_cb.setCurrentText("9600")
        rl.addWidget(self.baud_rate_cb)
        self.data_bits_cb = QComboBox(toolTip="Data bits")
        self.data_bits_cb.addItems(["7", "8"])
        self.data_bits_cb.setCurrentText("8")
        rl.addWidget(self.data_bits_cb)
        self.parity_cb = QComboBox(toolTip="Parity: N - none, E - even, O - odd")
        self.parity_cb.addItems(["N", "E", "O"])
        rl.addWidget(self.parity_cb)
        self.stop_bits_cb = QComboBox(toolTip="Stop bits")
        self.stop_bits_cb.addItems(["1", "2"])
        rl.addWidget(self.stop_bits_cb)
        tl.addWidget(self.rtu_params_widget)
        self.populate_com_ports()

        # TCP Parameters
        self.tcp_params_widget = QWidget()
        cl = QHBoxLayout(self.tcp_params_widget)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(6)
        cl.addWidget(self._field("Listen on"))
        self.ip_address_le = QLineEdit("0.0.0.0", minimumWidth=130,
                                       toolTip="0.0.0.0 - all network interfaces, 127.0.0.1 - local only")
        cl.addWidget(self.ip_address_le)
        cl.addWidget(self._field(":"))
        self.port_le = QLineEdit("502", maximumWidth=64, toolTip="TCP port")
        cl.addWidget(self.port_le)
        tl.addWidget(self.tcp_params_widget)
        self.tcp_params_widget.hide()

        tl.addSpacing(6)
        self.start_btn = QPushButton("Start", objectName="primary", icon=icon(G_PLAY, ACCENT_INK),
                                     toolTip="Start / stop the slave server")
        self.start_btn.clicked.connect(self.toggle_server)
        tl.addWidget(self.start_btn)

        tl.addStretch(1)
        self.state_dot = QLabel("●", objectName="statusDot")
        self.state_label = QLabel("Stopped")
        tl.addWidget(self.state_dot)
        tl.addWidget(self.state_label)
        root.addWidget(top)

        # --- Pasek narzędzi mapy rejestrów ---
        bar = QFrame(objectName="toolbar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(14, 8, 14, 8)
        bl.setSpacing(6)
        self.add_btn = QPushButton("Add", objectName="primary", icon=icon(G_ADD, ACCENT_INK), toolTip="Add registers")
        self.add_btn.clicked.connect(self.add_registers)
        bl.addWidget(self.add_btn)
        self.edit_btn = QPushButton("Edit", icon=icon(G_EDIT), toolTip="Edit the selected register definition")
        self.edit_btn.clicked.connect(self.edit_selected)
        bl.addWidget(self.edit_btn)
        self.remove_btn = QPushButton("Remove", icon=icon(G_DELETE), toolTip="Remove the selected registers (Del)")
        self.remove_btn.clicked.connect(self.remove_selected)
        bl.addWidget(self.remove_btn)
        self.clear_btn = QPushButton("Clear all", icon=icon(G_CLEAR), toolTip="Remove all register definitions")
        self.clear_btn.clicked.connect(self.clear_all)
        bl.addWidget(self.clear_btn)
        bl.addSpacing(10)
        self.random_btn = QPushButton("Random", icon=icon(G_SHUFFLE),
                                      toolTip="Random values for the selected registers (range and interval)")
        self.random_btn.clicked.connect(lambda: self.configure_random())
        bl.addWidget(self.random_btn)
        bl.addSpacing(10)
        self.import_btn = QPushButton("Import", icon=icon(G_OPEN), toolTip="Import the register map from a CSV file")
        self.import_btn.clicked.connect(self.import_csv)
        bl.addWidget(self.import_btn)
        self.export_btn = QPushButton("Export", icon=icon(G_SAVE), toolTip="Export the register map to a CSV file")
        self.export_btn.clicked.connect(self.export_csv)
        bl.addWidget(self.export_btn)
        bl.addStretch(1)
        bl.addWidget(self._field("Slave"))
        self.slave_filter_cb = QComboBox(minimumWidth=70)
        self.slave_filter_cb.addItem("All", None)
        self.slave_filter_cb.currentIndexChanged.connect(self.rebuild_table)
        bl.addWidget(self.slave_filter_cb)
        bl.addWidget(self._field("Show"))
        self.filter_cb = QComboBox(minimumWidth=170)
        self.filter_cb.addItem("All", None)
        for code, label in TABLES.items():
            self.filter_cb.addItem(label, code)
        self.filter_cb.currentIndexChanged.connect(self.rebuild_table)
        bl.addWidget(self.filter_cb)
        bl.addSpacing(10)
        self.show_log_btn = QPushButton("Log", checkable=True, checked=True, icon=icon(G_LIST),
                                        toolTip="Show / hide the transmission log")
        self.show_log_btn.toggled.connect(self.on_log_toggled)
        bl.addWidget(self.show_log_btn)
        root.addWidget(bar)

        # --- Ciało: panel boczny | rejestry + log ---
        self.hsplit = QSplitter(Qt.Orientation.Horizontal, childrenCollapsible=False)
        root.addWidget(self.hsplit, 1)

        side = QFrame(objectName="sidebar")
        side.setMinimumWidth(230)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(14, 14, 14, 12)
        sl.setSpacing(6)
        sl.addWidget(QLabel("SLAVE SETTINGS", objectName="sectionTitle"))
        sl.addWidget(self._field("Default Slave ID"))
        self.slave_id_sb = self._spin(1, 247, 1)
        self.slave_id_sb.setToolTip("Slave ID used for new registers and CSV rows without slave_id.\n"
                                    "This device always responds, even without defined registers.\n"
                                    "Other devices are created by assigning registers to other Slave IDs.")
        self.slave_id_sb.valueChanged.connect(self.apply_slave_settings)
        sl.addWidget(self.slave_id_sb)
        sl.addWidget(self._field("Response delay"))
        self.delay_sb = self._spin(0, 30000, 0, " ms")
        self.delay_sb.valueChanged.connect(self.apply_slave_settings)
        sl.addWidget(self.delay_sb)
        sl.addWidget(self._field("Undefined registers"))
        self.undefined_mode_cb = QComboBox()
        for code, label in UNDEFINED_MODES.items():
            self.undefined_mode_cb.addItem(label, code)
        self.undefined_mode_cb.setToolTip("Response to requests that refer to registers not defined in the Register Map")
        self.undefined_mode_cb.currentIndexChanged.connect(self.apply_slave_settings)
        sl.addWidget(self.undefined_mode_cb)
        self.respond_all_cb = QCheckBox("Respond to any Unit ID")
        self.respond_all_cb.setToolTip("Requests to Unit IDs without a simulated device are served by the default slave")
        self.respond_all_cb.toggled.connect(self.apply_slave_settings)
        sl.addWidget(self.respond_all_cb)
        sl.addSpacing(14)

        sl.addWidget(QLabel("RANDOM VALUES", objectName="sectionTitle"))
        self.random_run_cb = QCheckBox("Generate random values", checked=True)
        self.random_run_cb.setToolTip("Run / pause all random value generators")
        sl.addWidget(self.random_run_cb)
        self.random_info_label = QLabel(objectName="hint")
        self.random_info_label.setWordWrap(True)
        sl.addWidget(self.random_info_label)
        sl.addSpacing(14)

        sl.addWidget(QLabel("STATISTICS", objectName="sectionTitle"))
        grid = QGridLayout()
        grid.setSpacing(6)
        self.stat_cards = {}
        for i, (key, label) in enumerate((("requests", "Requests"), ("responses", "Responses"), ("exceptions", "Exceptions"),
                                          ("errors", "Errors"), ("ignored", "Ignored"), ("clients", "TCP clients"))):
            card = QFrame(objectName="card")
            cv = QVBoxLayout(card)
            cv.setContentsMargins(10, 6, 10, 6)
            cv.setSpacing(0)
            value = QLabel("–", objectName="cardValue")
            cv.addWidget(value)
            cv.addWidget(QLabel(label, objectName="cardLabel"))
            grid.addWidget(card, i // 2, i % 2)
            self.stat_cards[key] = value
        sl.addLayout(grid)
        sl.addStretch(1)
        hint = QLabel("Double-click a value to change it, other columns to edit the definition. "
                      "Right-click for more options.", objectName="hint")
        hint.setWordWrap(True)
        sl.addWidget(hint)
        self.hsplit.addWidget(side)

        self.vsplit = QSplitter(Qt.Orientation.Vertical, childrenCollapsible=False)
        self.registers_table = QTableWidget()
        self.registers_table.setColumnCount(10)
        self.registers_table.setHorizontalHeaderLabels([
            "SLAVE", "TABLE", "ADDRESS", "ADDRESS (HEX)", "TYPE", "ORDER", "RAW VALUE", "VALUE", "RANDOM", "DESCRIPTION"
        ])
        self.registers_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.registers_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.registers_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.registers_table.setAlternatingRowColors(True)
        self.registers_table.setShowGrid(False)
        self.registers_table.setFont(mono_font())
        self.registers_table.cellDoubleClicked.connect(self.on_table_double_click)
        self.registers_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.registers_table.customContextMenuRequested.connect(self.table_context_menu)
        vh = self.registers_table.verticalHeader()
        vh.setVisible(False)
        vh.setDefaultSectionSize(24)
        hh = self.registers_table.horizontalHeader()
        hh.setHighlightSections(False)
        hh.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        hh.setStretchLastSection(True)
        for col, width in enumerate([55, 175, 70, 100, 75, 60, 150, 130, 170]):
            self.registers_table.setColumnWidth(col, width)
        self.vsplit.addWidget(self.registers_table)

        delete_shortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Delete), self.registers_table)
        delete_shortcut.activated.connect(self.remove_selected)

        self.log_window = LogPanel(self) # Panel logu transmisji
        self.vsplit.addWidget(self.log_window)
        self.vsplit.setStretchFactor(0, 3)
        self.vsplit.setStretchFactor(1, 2)
        self.vsplit.setSizes([440, 240])
        self.hsplit.addWidget(self.vsplit)
        self.hsplit.setStretchFactor(1, 1)
        self.hsplit.setSizes([240, 1040])

        # Status Bar
        sb = self.statusBar()
        sb.setSizeGripEnabled(False)
        self.status_message_label = QLabel("Ready")
        sb.addWidget(self.status_message_label, 1)
        self.stats_label = QLabel("")
        sb.addPermanentWidget(self.stats_label)
        sb.addPermanentWidget(QLabel(f"v{self.__version__}"))
        self.update_status_bar_stats()

    # --- Konfiguracja połączenia ---

    def populate_com_ports(self):
        """Populates the port list (device name + description), keeping the current selection on refresh."""
        current = self.com_port_cb.currentData()
        self.com_port_cb.clear()
        ports = sorted(serial.tools.list_ports.comports(), key=lambda p: (len(p.device), p.device)) # COM3 przed COM12
        for port in ports:
            desc = port.description if port.description and port.description != "n/a" else ""
            if desc.endswith(f"({port.device})"):
                desc = desc[: -len(port.device) - 2].strip()
            self.com_port_cb.addItem(f"{port.device}  ·  {desc}" if desc else port.device, port.device)
        if not ports:
            self.com_port_cb.addItem("No COM ports", None)
        index = self.com_port_cb.findData(current)
        if index >= 0:
            self.com_port_cb.setCurrentIndex(index)

    def on_connection_type_changed(self, index):
        """Toggles visibility of RTU/TCP parameters based on selected connection type."""
        self.connection_type = "RTU" if index == 0 else "TCP"
        self.rtu_btn.setChecked(index == 0)
        self.tcp_btn.setChecked(index == 1)
        self.rtu_params_widget.setVisible(index == 0)
        self.tcp_params_widget.setVisible(index == 1)

    def set_connection_type(self, connection_type):
        self.on_connection_type_changed(0 if connection_type == "RTU" else 1)

    def set_status(self, text, color=""):
        self.status_message_label.setText(text)
        self.status_message_label.setStyleSheet(f"color: {STATUS_COLORS.get(color, color)};" if color else "")

    def update_server_buttons(self):
        running = self.server is not None
        if running:
            self.start_btn.setText("Stop")
            self.start_btn.setObjectName("danger")
            self.start_btn.setIcon(icon(G_STOP, "#ffb3b3"))
            self.state_label.setText(f"Running · {self.server.describe()}")
            self.state_dot.setStyleSheet(f"color: {C_GREEN};")
            self.state_label.setStyleSheet(f"color: {C_TEXT};")
        else:
            self.start_btn.setText("Start")
            self.start_btn.setObjectName("primary")
            self.start_btn.setIcon(icon(G_PLAY, ACCENT_INK))
            self.state_label.setText("Stopped")
            self.state_dot.setStyleSheet(f"color: {C_DIM};")
            self.state_label.setStyleSheet(f"color: {C_MUTED};")
        repolish(self.start_btn)
        for w in (self.rtu_btn, self.tcp_btn, self.rtu_params_widget, self.tcp_params_widget):
            w.setEnabled(not running)

    def toggle_server(self):
        if self.server:
            self.stop_server()
        else:
            self.start_server()

    def apply_slave_settings(self):
        """Ustawienia slave'a można zmieniać w trakcie pracy serwera."""
        self.store.undefined_mode = self.undefined_mode_cb.currentData()
        if self.store.default_slave != self.slave_id_sb.value():
            self.store.default_slave = self.slave_id_sb.value()
            self.update_slave_filter()
        if self.server:
            self.server.respond_all = self.respond_all_cb.isChecked()
            self.server.delay_ms = self.delay_sb.value()

    def start_server(self):
        if self.server:
            return
        common = dict(
            respond_all=self.respond_all_cb.isChecked(),
            delay_ms=self.delay_sb.value(),
        )
        try:
            if self.connection_type == "RTU":
                port = self.com_port_cb.currentData()
                if not port:
                    QMessageBox.warning(self, "Port Error", "No COM port selected.")
                    return
                server = RtuSlaveServer(
                    self.store, self.log_bus.log, port,
                    baudrate=int(self.baud_rate_cb.currentText()),
                    parity=self.parity_cb.currentText(),
                    bytesize=int(self.data_bits_cb.currentText()),
                    stopbits=int(self.stop_bits_cb.currentText()),
                    **common)
            else:
                host = self.ip_address_le.text().strip() or "0.0.0.0"
                port = int(self.port_le.text())
                if not 1 <= port <= 65535:
                    raise ValueError("TCP port must be in range 1-65535")
                server = TcpSlaveServer(self.store, self.log_bus.log, host, port, **common)
            self.store.undefined_mode = self.undefined_mode_cb.currentData()
            self.store.default_slave = self.slave_id_sb.value()
            server.start()
        except (OSError, ValueError, serial.SerialException) as e:
            self.set_status(f"Cannot start server: {e}", "red")
            self.log_bus.log("ERROR", self.connection_type, b"", f"Cannot start server: {e}")
            return
        self.server = server
        devices = ", ".join(map(str, self.store.device_ids()))
        self.set_status(f"Server running: {server.describe()}, slave ID(s): {devices}.", "green")
        self.update_server_buttons()
        self.update_status_bar_stats()

    def stop_server(self, failed=False):
        if self.server:
            self.server.stop()
            self.server = None
        if failed:
            self.set_status("Server stopped because of a communication error (see Transmission Log).", "red")
        else:
            self.set_status("Server stopped.")
        self.update_server_buttons()

    def on_log_toggled(self, visible):
        self.log_window.setVisible(visible)

    def show_log_window(self):
        self.show_log_btn.setChecked(True)

    # --- Tabela rejestrów ---

    def update_slave_filter(self):
        """Odświeża listę urządzeń w filtrze 'Slave', zachowując bieżący wybór."""
        current = self.slave_filter_cb.currentData()
        self.slave_filter_cb.blockSignals(True)
        self.slave_filter_cb.clear()
        self.slave_filter_cb.addItem("All", None)
        for slave in self.store.device_ids():
            self.slave_filter_cb.addItem(str(slave), slave)
        index = self.slave_filter_cb.findData(current)
        self.slave_filter_cb.setCurrentIndex(index if index >= 0 else 0)
        self.slave_filter_cb.blockSignals(False)
        if index < 0 and current is not None: # wybrane urządzenie zniknęło - pokaż wszystkie
            self.rebuild_table()

    def rebuild_table(self):
        """Pełna przebudowa tabeli po zmianie definicji lub filtra."""
        self.update_slave_filter()
        table_filter = self.filter_cb.currentData()
        slave_filter = self.slave_filter_cb.currentData()
        with self.store.lock:
            self.visible_defs = [d for d in self.store.defs
                                 if (table_filter is None or d.table == table_filter)
                                 and (slave_filter is None or d.slave_id == slave_filter)]
        self.highlighted_rows = set()
        self.registers_table.setRowCount(len(self.visible_defs))
        for row, d in enumerate(self.visible_defs):
            items = [
                str(d.slave_id),
                TABLES[d.table],
                str(d.address),
                f"0x{d.address:04X}",
                d.dtype,
                d.order if d.count > 1 else "-",
                "",
                "",
                describe_random(d, d.random) if d.random else "",
                d.description,
            ]
            for col, text in enumerate(items):
                item = QTableWidgetItem(text)
                if col == self.COL_RANDOM:
                    item.setForeground(QColor(ACCENT))
                elif col in (self.COL_SLAVE, self.COL_TABLE, self.COL_ADDR_HEX, self.COL_ORDER, self.COL_DESC):
                    item.setForeground(QColor(C_MUTED))
                self.registers_table.setItem(row, col, item)
        self.refresh_values()
        self.update_status_bar_stats()

    def refresh_values(self):
        """Aktualizuje kolumny wartości i podświetla rejestry zapisane niedawno przez mastera."""
        now = time.monotonic()
        highlighted = set()
        for row, d in enumerate(self.visible_defs):
            raw_item = self.registers_table.item(row, self.COL_RAW)
            value_item = self.registers_table.item(row, self.COL_VALUE)
            if raw_item is None or value_item is None:
                continue
            raw_item.setText(self.store.raw_text(d))
            value_item.setText(format_value(d.dtype, self.store.get_value(d)))
            if now - self.store.last_write_time(d) < self.HIGHLIGHT_SECONDS:
                highlighted.add(row)
        for row in highlighted | self.highlighted_rows:
            color = WRITE_HIGHLIGHT if row in highlighted else None
            for col in range(self.registers_table.columnCount()):
                item = self.registers_table.item(row, col)
                if item:
                    item.setData(Qt.ItemDataRole.BackgroundRole, color)
        self.highlighted_rows = highlighted

    def on_refresh_timer(self):
        if self.server and not self.server.is_alive():
            self.stop_server(failed=True)
        if self.store.consume_dirty() or self.highlighted_rows:
            self.refresh_values()
        self.update_status_bar_stats()

    def update_status_bar_stats(self):
        self.stats_label.setText(f"Slave ID(s): {', '.join(map(str, self.store.device_ids()))}  ·  "
                                 f"Registers: {len(self.store.defs)}")
        s = self.server.get_stats() if self.server else None
        for key, label in self.stat_cards.items():
            if s is None or (key == "clients" and not isinstance(self.server, TcpSlaveServer)):
                label.setText("–")
            else:
                label.setText(str(s[key]))
            bad = s is not None and key in ("errors", "exceptions") and s[key]
            label.setStyleSheet(f"color: {STATUS_RED if key == 'errors' else STATUS_ORANGE};" if bad else "")
        count = sum(1 for d in self.store.defs if d.random)
        if not count:
            self.random_info_label.setText("No registers with random values. Select registers and click Random.")
        else:
            state = "running" if self.random_run_cb.isChecked() else "paused"
            self.random_info_label.setText(f"{count} register(s) with random values ({state}).")

    def selected_defs(self):
        rows = sorted({index.row() for index in self.registers_table.selectionModel().selectedRows()})
        return [self.visible_defs[r] for r in rows if r < len(self.visible_defs)]

    def next_free_address(self, slave, table):
        with self.store.lock:
            ends = [d.address + d.count for d in self.store.defs if d.table == table and d.slave_id == slave]
        return min(max(ends, default=0), 65535)

    def add_registers(self):
        selected = self.selected_defs()
        if selected:
            slave, table = selected[-1].slave_id, selected[-1].table
        else:
            slave = self.slave_filter_cb.currentData() or self.store.default_slave
            table = self.filter_cb.currentData() or "HR"
        dialog = RegisterDefDialog(self, default_slave=slave, default_table=table,
                                   default_address=self.next_free_address(slave, table),
                                   next_free_address=self.next_free_address)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        r = dialog.result_data
        width = register_count(r["dtype"])
        added, errors = 0, []
        for i in range(r["count"]):
            d = RegisterDef(r["table"], r["address"] + i * width, r["dtype"], r["order"], r["description"],
                            slave_id=r["slave_id"])
            try:
                self.store.add_definition(d, r["value"])
                added += 1
            except ValueError as e:
                errors.append(str(e))
        self.rebuild_table()
        if errors:
            self.set_status(f"Added {added} register(s), {len(errors)} skipped.", "orange")
            QMessageBox.warning(self, "Add Registers", f"Added {added}, skipped {len(errors)}:\n\n" + "\n".join(errors[:15])
                                + ("\n..." if len(errors) > 15 else ""))
        else:
            self.set_status(f"Added {added} register(s).")

    def edit_definition(self, d):
        dialog = RegisterDefDialog(self, definition=d, value=self.store.get_value(d))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        r = dialog.result_data
        new = RegisterDef(r["table"], r["address"], r["dtype"], r["order"], r["description"], slave_id=r["slave_id"],
                          random=d.random if r["dtype"] == d.dtype else None)
        try:
            self.store.replace_definition(d, new, r["value"])
        except ValueError as e:
            QMessageBox.warning(self, "Edit Register", str(e))
            return
        self.rebuild_table()
        self.set_status(f"Updated slave {new.slave_id} {TABLES[new.table]} {new.address}.")

    def edit_selected(self):
        selected = self.selected_defs()
        if len(selected) != 1:
            QMessageBox.information(self, "Edit Register", "Select exactly one register to edit.")
            return
        self.edit_definition(selected[0])

    def edit_value(self, d):
        dialog = ModbusValueEditor(d, self.store.get_value(d), self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.new_value is not None:
            try:
                self.store.set_value(d, dialog.new_value)
            except ValueError as e:
                QMessageBox.warning(self, "Error", str(e))
                return
            self.refresh_values()
            self.set_status(f"Slave {d.slave_id} {TABLES[d.table]} {d.address} = {format_value(d.dtype, dialog.new_value)}")

    def on_table_double_click(self, row, column):
        """Podwójne kliknięcie na wartości - edycja wartości, w pozostałych kolumnach - edycja definicji."""
        if row >= len(self.visible_defs):
            return
        d = self.visible_defs[row]
        if column in (self.COL_VALUE, self.COL_RAW):
            self.edit_value(d)
        else:
            self.edit_definition(d)

    def table_context_menu(self, pos):
        row = self.registers_table.rowAt(pos.y())
        if row >= 0 and row not in {i.row() for i in self.registers_table.selectionModel().selectedRows()}:
            self.registers_table.selectRow(row)
        selected = self.selected_defs()
        menu = QMenu(self)
        if len(selected) == 1:
            d = selected[0]
            menu.addAction(icon(G_EDIT), "Change value...", lambda: self.edit_value(d))
            menu.addAction("Edit definition...", lambda: self.edit_definition(d))
            menu.addSeparator()
        random_action = menu.addAction(icon(G_SHUFFLE), "Random values...", lambda: self.configure_random(selected))
        random_action.setEnabled(bool(selected))
        with_random = [d for d in selected if d.random]
        off_action = menu.addAction("Stop random values", lambda: self.disable_random(with_random))
        off_action.setEnabled(bool(with_random))
        menu.addSeparator()
        menu.addAction(icon(G_ADD), "Add registers...", self.add_registers)
        remove_action = menu.addAction(icon(G_DELETE), "Remove", self.remove_selected)
        remove_action.setEnabled(bool(selected))
        menu.exec(self.registers_table.viewport().mapToGlobal(pos))

    def configure_random(self, defs=None):
        defs = defs or self.selected_defs()
        if not defs:
            QMessageBox.information(self, "Random Values", "Select the registers that should get random values.")
            return
        dialog = RandomValueDialog(defs, self)
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.configs:
            return
        for d, cfg in dialog.configs.items():
            d.random = cfg
            self.random_due.pop(d, None) # pierwsza zmiana od razu
        self.rebuild_table()
        self.set_status(f"Random values enabled for {len(defs)} register(s).")

    def disable_random(self, defs):
        for d in defs:
            d.random = None
        self.rebuild_table()
        self.set_status(f"Random values stopped for {len(defs)} register(s).")

    def on_random_timer(self):
        """Losowe zmiany wartości - każdy rejestr ze swoim interwałem."""
        if not self.random_run_cb.isChecked():
            return
        now = time.monotonic()
        with self.store.lock:
            defs = [d for d in self.store.defs if d.random]
        due_times = {}
        changed = False
        for d in defs:
            interval = d.random.interval_ms / 1000.0
            due = self.random_due.get(d)
            if due is None or now >= due:
                try:
                    self.store.set_value(d, random_value(d, d.random))
                    changed = True
                except (ValueError, TypeError):
                    pass
                # równy rytm; po pauzie/przeciążeniu bez nadrabiania zaległych zmian
                due = due + interval if due is not None and now - due < interval else now + interval
            due_times[d] = due
        self.random_due = due_times
        if changed:
            self.store.dirty = True # tabela odświeżana przez refresh_timer (maks. 4 razy na sekundę)

    def remove_selected(self):
        selected = self.selected_defs()
        if not selected:
            return
        self.store.remove_definitions(selected)
        self.rebuild_table()
        self.set_status(f"Removed {len(selected)} register(s).")

    def clear_all(self):
        if not self.store.defs:
            return
        if QMessageBox.question(self, "Clear All", "Remove all register definitions?") != QMessageBox.StandardButton.Yes:
            return
        self.store.clear()
        self.rebuild_table()
        self.set_status("Register map cleared.")

    # --- Import / eksport CSV ---
    # Format: slave_id;table;address;data_type;byte_order;value;description
    # Import automatycznie rozpoznaje separator (',' ';' lub tab) i akceptuje przecinek dziesiętny.
    # Kolumna slave_id jest opcjonalna - brak oznacza domyślny Slave ID.
    # Kolumny random_* (opcjonalne) - generator losowych wartości; pusty random_interval_ms = wyłączony.

    CSV_COLUMNS = ["slave_id", "table", "address", "data_type", "byte_order", "value", "description",
                   "random_min", "random_max", "random_interval_ms", "random_decimals"]

    def export_csv(self):
        if not self.store.defs:
            QMessageBox.information(self, "Export CSV", "Register map is empty.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export Register Configuration", "registers.csv",
                                              "CSV files (*.csv);;All files (*)")
        if not path:
            return
        try:
            with self.store.lock:
                rows = [[d.slave_id, TABLE_CSV_NAMES[d.table], d.address, d.dtype, d.order,
                         format_value(d.dtype, self.store.get_value(d)), d.description] + self.random_csv_cells(d)
                        for d in self.store.defs]
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f, delimiter=";")
                writer.writerow(self.CSV_COLUMNS)
                writer.writerows(rows)
        except OSError as e:
            QMessageBox.critical(self, "Export CSV", f"Cannot write file: {e}")
            return
        self.set_status(f"Exported {len(rows)} register(s) to {path}")

    @staticmethod
    def random_csv_cells(d):
        cfg = d.random
        if cfg is None:
            return ["", "", "", ""]
        if d.dtype == "BOOL":
            return ["", "", cfg.interval_ms, ""]
        return [format_value(d.dtype, cfg.minimum), format_value(d.dtype, cfg.maximum), cfg.interval_ms,
                cfg.decimals if d.dtype.startswith("FLOAT") else ""]

    @staticmethod
    def parse_random(dtype, order, cell):
        """Konfiguracja generatora z kolumn random_* (None - brak)."""
        interval_text = cell("random_interval_ms")
        if not interval_text:
            return None
        interval = parse_value("UINT32", interval_text)
        if interval < RANDOM_MIN_INTERVAL_MS:
            raise ValueError(f"random_interval_ms must be at least {RANDOM_MIN_INTERVAL_MS}")
        if dtype == "BOOL":
            return RandomConfig(False, True, interval)
        if not cell("random_min") or not cell("random_max"):
            raise ValueError("random_min and random_max are required when random_interval_ms is set")
        minimum, maximum = parse_value(dtype, cell("random_min")), parse_value(dtype, cell("random_max"))
        if minimum > maximum:
            raise ValueError("random_min is greater than random_max")
        for v in (minimum, maximum):
            value_to_registers(dtype, order, v)
        decimals = parse_value("UINT16", cell("random_decimals")) if cell("random_decimals") else 2
        return RandomConfig(minimum, maximum, interval, min(decimals, 6))

    @staticmethod
    def parse_csv_rows(text, default_slave=1):
        """Zwraca (lista (RegisterDef, wartość, nr_linii), lista błędów)."""
        try:
            delimiter = csv.Sniffer().sniff(text.split("\n", 1)[0], delimiters=",;\t").delimiter
        except csv.Error:
            delimiter = ";"
        reader = csv.reader(text.splitlines(), delimiter=delimiter)
        rows = list(reader)
        if not rows:
            return [], ["File is empty"]
        header = [h.strip().lower() for h in rows[0]]
        if "table" not in header or "address" not in header:
            return [], ["Missing header row (required columns: table, address)"]
        index = {name: header.index(name) for name in ModbusSlaveApp.CSV_COLUMNS if name in header}

        def cell(row, name):
            i = index.get(name)
            return row[i].strip() if i is not None and i < len(row) else ""

        result, errors = [], []
        for line_no, row in enumerate(rows[1:], start=2):
            if not any(c.strip() for c in row) or row[0].strip().startswith("#"):
                continue
            try:
                slave_text = cell(row, "slave_id")
                slave = parse_value("UINT16", slave_text) if slave_text else default_slave
                if not 1 <= slave <= 247:
                    raise ValueError(f"slave_id {slave} out of range 1-247")
                table = TABLE_ALIASES.get(cell(row, "table").lower())
                if table is None:
                    raise ValueError(f"unknown table '{cell(row, 'table')}'")
                address = parse_value("UINT16", cell(row, "address")) # dziesiętnie lub 0x...
                if not 0 <= address <= 65535:
                    raise ValueError(f"address {address} out of range")
                dtype = cell(row, "data_type").upper() or ("BOOL" if table in BIT_TABLES else "UINT16")
                dtype = dtype.split(" ")[0] # akceptuje również pełne etykiety, np. "FLOAT32 (32-bit Float)"
                if table in BIT_TABLES:
                    if dtype not in ("BOOL", "BOOLEAN", "BIT"):
                        raise ValueError(f"data type for {TABLES[table]} must be BOOL")
                    dtype = "BOOL"
                elif dtype not in DATA_TYPES:
                    raise ValueError(f"unknown data type '{dtype}'")
                order = (cell(row, "byte_order").upper() or "ABCD").split(" ")[0]
                if order in ("-", ""):
                    order = "ABCD"
                if order not in BYTE_ORDERS:
                    raise ValueError(f"unknown byte order '{order}'")
                value = parse_value(dtype, cell(row, "value"))
                if dtype != "BOOL":
                    value_to_registers(dtype, order, value)
                random_cfg = ModbusSlaveApp.parse_random(dtype, order, lambda name: cell(row, name))
                result.append((RegisterDef(table, address, dtype, order, cell(row, "description"), slave_id=slave,
                                           random=random_cfg), value, line_no))
            except ValueError as e:
                errors.append(f"Line {line_no}: {e}")
        return result, errors

    def import_csv(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import Register Configuration", "",
                                              "CSV files (*.csv);;All files (*)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                text = f.read()
        except UnicodeDecodeError:
            with open(path, "r", encoding="cp1250") as f:
                text = f.read()
        except OSError as e:
            QMessageBox.critical(self, "Import CSV", f"Cannot read file: {e}")
            return

        parsed, errors = self.parse_csv_rows(text, self.store.default_slave)
        if not parsed and errors:
            QMessageBox.warning(self, "Import CSV", "Nothing imported:\n\n" + "\n".join(errors[:20]))
            return

        replace = True
        if self.store.defs:
            answer = QMessageBox.question(
                self, "Import CSV",
                "Replace the current register map?\n\nYes - replace, No - merge with existing registers.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No | QMessageBox.StandardButton.Cancel)
            if answer == QMessageBox.StandardButton.Cancel:
                return
            replace = answer == QMessageBox.StandardButton.Yes

        imported = 0
        with self.store.lock:
            if replace:
                self.store.clear()
            for d, value, line_no in parsed:
                try:
                    self.store.add_definition(d, value)
                    imported += 1
                except ValueError as e:
                    errors.append(f"Line {line_no}: {e}")
        self.rebuild_table()
        if errors:
            self.set_status(f"Imported {imported} register(s) from {os.path.basename(path)}, {len(errors)} row(s) skipped.", "orange")
            QMessageBox.warning(self, "Import CSV", f"Imported {imported} register(s). Skipped {len(errors)} row(s):\n\n"
                                + "\n".join(errors[:20]) + ("\n..." if len(errors) > 20 else ""))
        else:
            self.set_status(f"Imported {imported} register(s) from {os.path.basename(path)}.")

    def closeEvent(self, event):
        if self.server:
            self.server.stop()
            self.server = None
        self.random_timer.stop()
        super().closeEvent(event)


if __name__ == "__main__":
    try: # Własna ikona na pasku zadań Windows (zamiast ikony pythonw)
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("pymss.modbus.slave.simulator")
    except Exception:
        pass
    app = QApplication(sys.argv)
    window = ModbusSlaveApp()
    window.show()
    sys.exit(app.exec())
