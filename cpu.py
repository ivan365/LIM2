import os
import sys
from pathlib import Path
from typing import Optional

CURRENT_DIR = Path(__file__).resolve().parent
if str(CURRENT_DIR) not in sys.path:
    sys.path.insert(0, str(CURRENT_DIR))

try:
    from sim.bus import MemoryBus, RAMDevice, TextScreenDevice, UARTDevice, TimerDevice, PinBank, Pin
    from sim.devices import KeyboardDevice, IRQKeyboardDevice, Display24bppDevice, Display8bppDevice
    from sim.core import BaseCPU
    from sim.ui import run_sim, render_full_simulator_screen
except (ImportError, ValueError):
    from bus import MemoryBus, RAMDevice, TextScreenDevice, UARTDevice, TimerDevice, PinBank, Pin
    from devices import KeyboardDevice, IRQKeyboardDevice, Display24bppDevice, Display8bppDevice
    from core import BaseCPU
    from ui import run_sim, render_full_simulator_screen


class VectorList:
    """Прокси-список для 32 векторных регистров ($ir0..$ir15, $pv0..$pv15) с прямой привязкой к RegisterBank."""

    def __init__(self, regs):
        self._regs = regs

    def __getitem__(self, idx: int) -> int:
        if 0 <= idx < 16:
            return self._regs.get(f"ir{idx}")
        elif 16 <= idx < 32:
            return self._regs.get(f"pv{idx - 16}")
        raise IndexError(f"Vector index out of range: {idx}")

    def __setitem__(self, idx: int, val: int):
        if 0 <= idx < 16:
            self._regs.set(f"ir{idx}", val & 0xFFFFFFFF)
        elif 16 <= idx < 32:
            self._regs.set(f"pv{idx - 16}", val & 0xFFFFFFFF)
        else:
            raise IndexError(f"Vector index out of range: {idx}")

    def __len__(self) -> int:
        return 32

    def __iter__(self):
        for i in range(32):
            yield self[i]


class LIM2CPU(BaseCPU):
    """
    Процессор архитектуры LIM M2 (по спецификации LIM2 Technical Reference Manual Rev 2.1):
      - 16-битные регистры R0..R7, аккумуляторы ACCA/ACCB и остаточный регистр ALU_RESIDUAL
      - 32-битный указатель PTREG и стековый регистр SREG (SP) (линейная адресация до 4 ГБ)
      - 32-битный регистр состояния и управления FREG (ячейки 128=freg.l и 133=freg.h)
      - 8-битная внешняя шина данных D0..D7 с побайтовой сериализацией BIU (1, 2, 4 байта LE) и ожиданием RF (DWR=0 / WWR=1)
      - Многотактовая итеративная арифметика (макс. Fmax):
          * MUL: 8 итераций Radix-4 (2 бита/такт) + 2 байта выборки = 10 тактов
          * DIV / MOD: 16 итераций Radix-2 (shift-and-subtract) + 2 байта выборки = 18 тактов
      - Массив из 32 системных 32-битных векторов (IR0..IR15, PV0..PV13, PV14..PV15 границы RAM)
      - 4 встроенных аппаратных таймера (T1..T4, TSR) с переносом остатка тактов
      - 32 базовых опкода (0..31)
    """

    def __init__(self, name: str = "LIM M2", bus: Optional[MemoryBus] = None):
        super().__init__(name=name, bus=bus, pc_bits=32)

    def setup(self):
        """1. Свободное объявление регистров (имя, разрядность, начальное значение)."""
        # Регистры общего назначения (16 бит каждый)
        for i in range(8):
            self.reg(f"r{i}", bits=16, default=0, indexed=True, title=f"R{i}")

        # Служебные аккумуляторы и остаточная защёлка АЛУ
        self.reg("acca", bits=16, default=0, title="ACCA", is_acc=True, is_aux=True, block="ALU")
        self.reg("accb", bits=16, default=0, title="ACCB", is_acc=True, is_aux=True, block="ALU")
        self.reg("alu_residual", bits=16, default=0, title="RESID", is_aux=True, block="ALU")

        # Системный указатель стека SREG / SP (32 бита)
        self.reg("sreg", bits=32, default=0, aliases=["sp"], title="SREG", role="Stack 32b", block="SYS")

        # Регистр состояния и флагов FREG (32 бита):
        # [0]=ZF, [1]=CF, [2]=OF, [3]=EM, [4]=CMP0, [5]=CMP1, [6]=CLK0, [7]=CLK1,
        # [8]=SSRC, [9]=MIE, [10]=DWR, [11]=PRV, [12]=AIP, [13]=DBIT, [14]=SMOD, [15]=INTR,
        # [16]=WWR (Wait on Write), [17]=PCE (Page Cache Enable),
        # [18..21]=T1_IE..T4_IE, [22]=KBD_IE, [23]=DBG (Debug/SingleStep)
        flag_layout = [
            ("ZF", "Zero", 0),
            ("CF", "Carry", 1),
            ("OF", "Overflow", 2),
            ("EM", "ErrMath", 3),
            ("CMP0", "CmpBit0", 4),
            ("CMP1", "CmpBit1", 5),
            ("CLK0", "ClkBit0", 6),
            ("CLK1", "ClkBit1", 7),
            ("SSRC", "ShiftSrc", 8),
            ("MIE", "MasterInt", 9),
            ("DWR", "NoWait", 10),
            ("PRV", "Superv", 11),
            ("AIP", "AutoInc", 12),
            ("DBIT", "DispBit", 13),
            ("SMOD", "ShiftMod", 14),
            ("INTR", "InIntr", 15),
            # Старшие флаги 32-битного FREG (биты 16..31):
            ("WWR", "WaitOnWrite", 16),
            ("PCE", "PageCacheEn", 17),
            ("T1_IE", "T1IntEn", 18),
            ("T2_IE", "T2IntEn", 19),
            ("T3_IE", "T3IntEn", 20),
            ("T4_IE", "T4IntEn", 21),
            ("KBD_IE", "KbdIntEn", 22),
            ("DBG", "DebugTrap", 23),
        ]
        self.reg("freg", bits=32, default=0x00001800, title="FREG", is_flag=True, flag_layout=flag_layout, block="STATUS")

        # Расширенный 32-битный регистр указателя (до 4 ГБ)
        self.reg("ptreg", bits=32, default=0, title="PTREG", role="Pointer 32b", block="ADDR")

        # Таблица векторов прерываний (16 векторов: IR0..IR15, 32 бита)
        for i in range(16):
            self.compact_reg(f"ir{i}", bits=32, default=0, title=f"IR{i}", role="Interrupt Vector 32b", block="IVT")

        # Зоны защиты привилегий (14 регистров / 7 пар: PV0..PV13, 32 бита)
        for i in range(14):
            self.compact_reg(f"pv{i}", bits=32, default=0, title=f"PV{i}", role="Privilege Zone 32b", block="PROT")

        # Границы оперативной памяти RAM (2 регистра / 1 пара: PV14..PV15, 32 бита)
        self.compact_reg("pv14", bits=32, default=0, title="PV14", role="RAM Base 32b", block="PROT")
        self.compact_reg("pv15", bits=32, default=0, title="PV15", role="RAM Limit 32b", block="PROT")

        # Физические ножки процессора (PINS):
        self.pin("RD", mode="OUT", title="Read Strobe")
        self.pin("WR", mode="OUT", title="Write Strobe")
        self.pin("MREQ", mode="OUT", title="Memory Request")
        self.pin("IORQ", mode="OUT", title="I/O Request")
        self.pin("IRQ", mode="IN", title="Interrupt Request")
        self.pin("RDI", mode="IN", title="Raw Direct Interrupt")
        self.pin("IA", mode="OUT", title="Interrupt Acknowledge")
        self.pin("HALT", mode="OUT", title="Halt Output")
        self.pin("RESET", mode="IN", title="Reset Input")
        self.pin("RF", mode="IN", title="Ready Flag")

        self.vectors = VectorList(self.regs)
        self.ivt = self.vectors
        self.sys_regs_ext = [0] * 15

        # 4 встроенных аппаратных таймера (кодируются в 15 ячейках 64..78):
        self.t1_cnt = 0
        self.t1_match = 0
        self.t1_time = 0
        self.t2_cnt = 0
        self.t2_reload = 0
        self.t3_cnt = 0
        self.t4_cnt = 0
        self.t4_reload = 0
        self.tsr = 0

        # Состояние BIU, телеметрия тактов и отслеживание инициализированных векторов IVT:
        self._step_bus_cycles = 0
        self._step_wait_cycles = 0
        self._step_alu_cycles = 0
        self.last_instruction_cycles = 0
        self.last_wait_cycles = 0
        self._vector_configured = [False] * 16

    def on_start(self):
        """2. Аппаратный сброс (RESET): напрямую PC=0x00000000 (без чтения INT_VEC0), FREG=0x00001800."""
        self.pc = 0x00000000
        self.acca = 0
        self.accb = 0
        self.alu_residual = 0
        # При старте/сбросе: PRV=1 (бит 11), AIP=1 (бит 12), DWR=0 (бит 10):
        self.freg = 0x00001800
        self.ptreg = 0
        self.sreg = 0
        self.sys_regs_ext = [0] * 15

        # Сброс встроенных аппаратных таймеров:
        self.t1_cnt = 0
        self.t1_match = 0
        self.t1_time = 0
        self.t2_cnt = 0
        self.t2_reload = 0
        self.t3_cnt = 0
        self.t4_cnt = 0
        self.t4_reload = 0
        self.tsr = 0

        self._step_bus_cycles = 0
        self._step_wait_cycles = 0
        self._step_alu_cycles = 0
        self.last_instruction_cycles = 0
        self.last_wait_cycles = 0
        self._vector_configured = [False] * 16

        for i in range(32):
            self.vectors[i] = 0
        for i in range(8):
            self.set_reg(i, 0)
        if hasattr(self, "pins"):
            self.pins.HALT.set(0)
            self.pins.IA.set(0)
            self.pins.RD.set(0)
            self.pins.WR.set(0)
        if hasattr(self.bus, "set_mode"):
            self.bus.set_mode("32bit")

    def _sync_tsr_to_freg_hi(self) -> None:
        """Синхронизирует зеркальные маски T1_IE..T4_IE из TSR[11:8] в FREG_HI[21:18]."""
        t1_ie = (self.tsr >> 11) & 1
        t2_ie = (self.tsr >> 10) & 1
        t3_ie = (self.tsr >> 9) & 1
        t4_ie = (self.tsr >> 8) & 1
        mask = (t1_ie << 18) | (t2_ie << 19) | (t3_ie << 20) | (t4_ie << 21)
        self.freg = (self.freg & ~(0xF << 18)) | mask

    def _sync_freg_hi_to_tsr(self) -> None:
        """Синхронизирует зеркальные маски T1_IE..T4_IE из FREG_HI[21:18] в TSR[11:8]."""
        t1_ie = (self.freg >> 18) & 1
        t2_ie = (self.freg >> 19) & 1
        t3_ie = (self.freg >> 20) & 1
        t4_ie = (self.freg >> 21) & 1
        mask = (t1_ie << 11) | (t2_ie << 10) | (t3_ie << 9) | (t4_ie << 8)
        self.tsr = (self.tsr & ~(0xF << 8)) | mask
        self.sys_regs_ext[78 - 64] = self.tsr & 0xFFFF

    def read_sys_cell(self, reg_id: int) -> int:
        """Чтение квантованной 16-битной ячейки системного регистра по её номеру REG_ID (0..255)."""
        if 0 <= reg_id < 64:
            vec_idx = reg_id // 2
            val32 = self.vectors[vec_idx]
            if reg_id % 2 == 0:
                return val32 & 0xFFFF
            else:
                return (val32 >> 16) & 0xFFFF
        elif 64 <= reg_id <= 78:
            if reg_id == 64: return self.t1_cnt & 0xFFFF
            elif reg_id == 65: return (self.t1_cnt >> 16) & 0xFFFF
            elif reg_id == 66: return self.t1_match & 0xFFFF
            elif reg_id == 67: return (self.t1_match >> 16) & 0xFFFF
            elif reg_id == 68: return self.t1_time & 0xFFFF
            elif reg_id == 69: return (self.t1_time >> 16) & 0xFFFF
            elif reg_id == 70: return self.t2_cnt & 0xFFFF
            elif reg_id == 71: return (self.t2_cnt >> 16) & 0xFFFF
            elif reg_id == 72: return self.t2_reload & 0xFFFF
            elif reg_id == 73: return (self.t2_reload >> 16) & 0xFFFF
            elif reg_id == 74: return self.t3_cnt & 0xFFFF
            elif reg_id == 75: return (self.t3_cnt >> 16) & 0xFFFF
            elif reg_id == 76: return self.t4_cnt & 0xFFFF
            elif reg_id == 77: return self.t4_reload & 0xFFFF
            elif reg_id == 78: return self.tsr & 0xFFFF
            return self.sys_regs_ext[reg_id - 64] & 0xFFFF
        elif reg_id == 128:
            return self.freg & 0xFFFF
        elif reg_id == 133:
            return (self.freg >> 16) & 0xFFFF
        elif reg_id == 129:
            return self.sreg & 0xFFFF
        elif reg_id == 130:
            return (self.sreg >> 16) & 0xFFFF
        elif reg_id == 131:
            return self.ptreg & 0xFFFF
        elif reg_id == 132:
            return (self.ptreg >> 16) & 0xFFFF
        return 0

    def _raise_fault(self, vector_num: int) -> bool:
        """
        Вызов аппаратной ловушки ядра (векторы 1..7, безусловно независимо от MIE).
        Срабатывает, если обработчик вектора был настроен (ненулевой или явно записан).
        """
        if 0 <= vector_num < 16 and (self.vectors[vector_num] != 0 or self._vector_configured[vector_num]):
            return self.trigger_irq(vector_num, force=True)
        return False

    def write_sys_cell(self, reg_id: int, val16: int) -> None:
        """Запись в квантованную 16-битную ячейку системного регистра с контролем привилегий."""
        val16 &= 0xFFFF
        if 0 <= reg_id < 64:
            vec_idx = reg_id // 2
            cur_prv = (self.freg >> 11) & 1
            # Защита зон привилегий (PVZ_VEC: векторы 16..29, ячейки 32..59):
            if 16 <= vec_idx <= 29 and cur_prv == 0 and not self.in_privilege_zone():
                self._raise_fault(3)  # PROT_FAULT
                return
            if 0 <= vec_idx < 16:
                self._vector_configured[vec_idx] = True
            old32 = self.vectors[vec_idx]
            if reg_id % 2 == 0:
                self.vectors[vec_idx] = (old32 & 0xFFFF0000) | val16
            else:
                self.vectors[vec_idx] = (old32 & 0x0000FFFF) | (val16 << 16)
        elif 64 <= reg_id <= 78:
            self.sys_regs_ext[reg_id - 64] = val16
            if reg_id == 64:
                self.t1_cnt = (self.t1_cnt & 0xFFFF0000) | val16
            elif reg_id == 65:
                self.t1_cnt = (self.t1_cnt & 0x0000FFFF) | (val16 << 16)
            elif reg_id == 66:
                self.t1_match = (self.t1_match & 0xFFFF0000) | val16
            elif reg_id == 67:
                self.t1_match = (self.t1_match & 0x0000FFFF) | (val16 << 16)
            elif reg_id == 68:
                self.t1_time = (self.t1_time & 0xFFFF0000) | val16
            elif reg_id == 69:
                self.t1_time = (self.t1_time & 0x0000FFFF) | (val16 << 16)
            elif reg_id == 70:
                self.t2_cnt = (self.t2_cnt & 0xFFFF0000) | val16
            elif reg_id == 71:
                self.t2_cnt = (self.t2_cnt & 0x0000FFFF) | (val16 << 16)
            elif reg_id == 72:
                self.t2_reload = (self.t2_reload & 0xFFFF0000) | val16
            elif reg_id == 73:
                self.t2_reload = (self.t2_reload & 0x0000FFFF) | (val16 << 16)
            elif reg_id == 74:
                self.t3_cnt = (self.t3_cnt & 0xFFFF0000) | val16
            elif reg_id == 75:
                self.t3_cnt = (self.t3_cnt & 0x0000FFFF) | (val16 << 16)
            elif reg_id == 76:
                self.t4_cnt = val16
            elif reg_id == 77:
                self.t4_reload = val16
            elif reg_id == 78:
                self.tsr = val16 & 0xFFF0
                self._sync_tsr_to_freg_hi()
        elif reg_id == 128:
            cur_prv = (self.freg >> 11) & 1
            target_prv = (val16 >> 11) & 1
            if cur_prv == 0 and target_prv == 1 and not self.in_privilege_zone():
                val16 &= ~(1 << 11)
                self.freg = (self.freg & 0xFFFF0000) | (val16 & 0xFFFF)
                self._raise_fault(3)  # PROT_FAULT: попытка повышения PRV вне зоны PZV
                return
            self.freg = (self.freg & 0xFFFF0000) | (val16 & 0xFFFF)
        elif reg_id == 133:
            self.freg = (self.freg & 0x0000FFFF) | ((val16 & 0x00FF) << 16)
            self._sync_freg_hi_to_tsr()
        elif reg_id == 129:
            self.sreg = (self.sreg & 0xFFFF0000) | val16
        elif reg_id == 130:
            self.sreg = (self.sreg & 0x0000FFFF) | (val16 << 16)
        elif reg_id == 131:
            self.ptreg = (self.ptreg & 0xFFFF0000) | val16
        elif reg_id == 132:
            self.ptreg = (self.ptreg & 0x0000FFFF) | (val16 << 16)

    def in_privilege_zone(self, pc: Optional[int] = None) -> bool:
        """Проверяет, попадает ли адрес в одну из 7 сконфигурированных зон привилегий ($pv0..$pv13)."""
        addr = self.pc if pc is None else pc
        for i in range(7):
            base = self.vectors[16 + 2 * i]
            limit = self.vectors[16 + 2 * i + 1]
            if base != 0 or limit != 0:
                if base <= addr <= limit:
                    return True
        return False

    def is_ram_address(self, addr: int) -> bool:
        """
        Проверяет, попадает ли адрес в диапазон оперативной памяти RAM ($pv14..$pv15 / векторы 30..31).
        К диапазону RAM разрешен доступ с любыми правами (включая пользовательский режим PRV=0).
        """
        ram_base = self.vectors[30]
        ram_limit = self.vectors[31]
        if ram_base == 0 and ram_limit == 0:
            return True
        return ram_base <= addr <= ram_limit

    def can_write_address(self, addr: int) -> bool:
        """
        Проверяет права доступа на запись по адресу addr:
        - К оперативной памяти (RAM) можно обращаться с ЛЮБЫМИ правами (включая PRV=0).
        - Ко всем остальным адресам (вне RAM) запись разрешена ТОЛЬКО с правами супервизора (PRV=1)
          либо при исполнении внутри одной из зон привилегий ($pv0..$pv13).
        """
        cur_prv = (self.freg >> 11) & 1
        if cur_prv == 1 or self.in_privilege_zone():
            return True
        return self.is_ram_address(addr)

    def is_rom_address(self, addr: int) -> bool:
        """Совместимость: адрес защищен от записи пользователем, если он находится вне диапазона RAM."""
        return not self.can_write_address(addr)

    # --------------------------------------------------------------------------
    # BIU (Bus Interface Unit): 8-битная сериализация 1/2/4 байта (Little-Endian)
    # и потактовое ожидание RF при DWR=0 / WWR=1
    # --------------------------------------------------------------------------
    def _find_bus_device(self, addr: int):
        """Находит подключенное устройство шины, которому принадлежит физический адрес."""
        devs = getattr(self.bus, "_devices_list", None)
        if devs:
            for dev in devs:
                if dev.start <= addr <= dev.end:
                    return dev
        return None

    def _device_has_wait_states(self, dev) -> bool:
        if dev is None:
            return False
        if getattr(dev, "latency", 0) > 0:
            return True
        if getattr(dev, "miss_latency", 0) > 0 or getattr(dev, "hit_latency", 0) > 0:
            return True
        return False

    def _biu_read8(self, addr: int) -> int:
        """1-байтовый цикл чтения BIU по шине D0..D7 с учетом DWR и RF wait states."""
        addr &= 0xFFFFFFFF
        self._step_bus_cycles += 1
        dwr = (self.freg >> 10) & 1
        dev = self._find_bus_device(addr)
        if dwr == 0 and self._device_has_wait_states(dev) and hasattr(self.bus, "read_handshake"):
            data, waits = self.bus.read_handshake(addr)
            self._step_wait_cycles += waits
            return data & 0xFF
        return self.bus.read8(addr) & 0xFF

    def _biu_read16(self, addr: int) -> int:
        """2-байтовый цикл чтения BIU (Little-Endian: addr -> lo, addr+1 -> hi)."""
        lo = self._biu_read8(addr)
        hi = self._biu_read8((addr + 1) & 0xFFFFFFFF)
        return ((hi << 8) | lo) & 0xFFFF

    def _biu_read32(self, addr: int) -> int:
        """4-байтовый цикл чтения BIU (Little-Endian: addr..addr+3)."""
        b0 = self._biu_read8(addr)
        b1 = self._biu_read8((addr + 1) & 0xFFFFFFFF)
        b2 = self._biu_read8((addr + 2) & 0xFFFFFFFF)
        b3 = self._biu_read8((addr + 3) & 0xFFFFFFFF)
        return ((b3 << 24) | (b2 << 16) | (b1 << 8) | b0) & 0xFFFFFFFF

    def _biu_write8(self, addr: int, val: int, check_wwr: bool = False) -> None:
        """1-байтовый цикл записи BIU по шине D0..D7 с учетом DWR, WWR и RF wait states."""
        addr &= 0xFFFFFFFF
        val &= 0xFF
        self._step_bus_cycles += 1
        dwr = (self.freg >> 10) & 1
        wwr = (self.freg >> 16) & 1
        is_ram = self.is_ram_address(addr)
        dev = self._find_bus_device(addr)
        need_wwr_handshake = check_wwr and (wwr == 1) and (not is_ram)
        need_dwr_handshake = (dwr == 0) and self._device_has_wait_states(dev)
        if (need_wwr_handshake or need_dwr_handshake) and hasattr(self.bus, "write_handshake"):
            waits = self.bus.write_handshake(addr, val)
            self._step_wait_cycles += waits
        else:
            self.bus.write8(addr, val)

    def _biu_write16(self, addr: int, val: int, check_wwr: bool = False) -> None:
        """2-байтовый цикл записи BIU (Little-Endian: addr <- lo, addr+1 <- hi)."""
        val &= 0xFFFF
        self._biu_write8(addr, val & 0xFF, check_wwr=check_wwr)
        self._biu_write8((addr + 1) & 0xFFFFFFFF, (val >> 8) & 0xFF, check_wwr=check_wwr)

    def _biu_write32(self, addr: int, val: int, check_wwr: bool = False) -> None:
        """4-байтовый цикл записи BIU (Little-Endian: addr..addr+3)."""
        val &= 0xFFFFFFFF
        self._biu_write8(addr, val & 0xFF, check_wwr=check_wwr)
        self._biu_write8((addr + 1) & 0xFFFFFFFF, (val >> 8) & 0xFF, check_wwr=check_wwr)
        self._biu_write8((addr + 2) & 0xFFFFFFFF, (val >> 16) & 0xFF, check_wwr=check_wwr)
        self._biu_write8((addr + 3) & 0xFFFFFFFF, (val >> 24) & 0xFF, check_wwr=check_wwr)

    def _fetch8(self) -> int:
        """Выборка 1 байта инструкции через BIU с продвижением PC."""
        b = self._biu_read8(self.pc)
        self.pc = (self.pc + 1) & 0xFFFFFFFF
        return b

    def _fetch16(self) -> int:
        """Выборка 16-битного слова (2 байта LE) через BIU с продвижением PC."""
        val = self._biu_read16(self.pc)
        self.pc = (self.pc + 2) & 0xFFFFFFFF
        return val

    def _fetch32(self) -> int:
        """Выборка 32-битного адреса (4 байта LE) через BIU с продвижением PC."""
        val = self._biu_read32(self.pc)
        self.pc = (self.pc + 4) & 0xFFFFFFFF
        return val

    # --------------------------------------------------------------------------
    # Аппаратные многотактовые алгоритмы АЛУ (Max-Fmax Radix-4 MUL & Radix-2 DIV/MOD)
    # --------------------------------------------------------------------------
    @staticmethod
    def _alu_mul_radix4(a: int, b: int):
        """
        8-тактовый итеративный умножитель Radix-4 (2 бита множителя за такт).
        Не требует комбинационной 16x16 матрицы -> крит. путь ограничен 16-бит сумматором.
        Возвращает: (low16, high16, alu_cycles=8).
        """
        a &= 0xFFFF
        b &= 0xFFFF
        acc = 0
        for step in range(8):
            pair = (b >> (2 * step)) & 0b11
            if pair == 1:
                acc += a << (2 * step)
            elif pair == 2:
                acc += a << (2 * step + 1)
            elif pair == 3:
                acc += (a + (a << 1)) << (2 * step)
        return acc & 0xFFFF, (acc >> 16) & 0xFFFF, 8

    @staticmethod
    def _alu_divmod_radix2(dividend: int, divisor: int):
        """
        16-тактовый итеративный делитель Radix-2 (shift-and-subtract).
        100% побитовая точность: A = Q * B + R, одновременно вычисляет частное и остаток.
        Возвращает: (quotient, remainder, alu_cycles=16).
        """
        dividend &= 0xFFFF
        divisor &= 0xFFFF
        rem = 0
        quot = 0
        for bit in range(15, -1, -1):
            rem = (rem << 1) | ((dividend >> bit) & 1)
            if rem >= divisor:
                rem -= divisor
                quot |= (1 << bit)
        return quot & 0xFFFF, rem & 0xFFFF, 16

    def trigger_irq(self, vector_num: int = 0, force: bool = False) -> bool:
        """
        Аппаратный вызов прерывания по вектору IRQ (0..15).
        Сохраняет 32-битный PC в стек SP (4 байтовых цикла BIU), устанавливает INTR=1 во FREG.
        """
        if not force and not (self.freg & (1 << 9)):
            return False

        # Сохранение 32-битного PC в стек SREG (SP) через BIU (4 последовательных байта LE)
        self.sreg = (self.sreg - 4) & 0xFFFFFFFF
        self._biu_write32(self.sreg, self.pc & 0xFFFFFFFF)

        vec_idx = min(15, max(0, vector_num))
        self.pc = self.vectors[vec_idx] & 0xFFFFFFFF
        self.freg |= (1 << 15)  # INTR = 1
        if hasattr(self, "pins"):
            self.pins.IRQ.set(0)
            self.pins.IA.set(1)  # Аппаратное подтверждение: IA = 1 (Interrupt Acknowledge)
        return True

    def _fetch_jump_target(self, src_mode: int) -> int:
        """
        Универсальный декодер целевого 32-битного адреса для инструкций ветвления (JMP, JO, JNO, JZ, JNZ, CALL):
          0 (00): Прямой 32-битный адрес imm32 (5 байтов)
          1 (01): Косвенный адрес из памяти [ADDR] (5 байтов + 4 байта чтение указателя)
          2 (10): Адрес из указателя [PTREG] (1 байт)
          3 (11): Адрес из пары РОН [Rh:Rl] (2 байта)
        """
        if src_mode == 0:
            return self._fetch32()
        elif src_mode == 1:
            ptr32 = self._fetch32()
            return self._biu_read32(ptr32)
        elif src_mode == 2:
            self._step_alu_cycles += 1
            return self.ptreg & 0xFFFFFFFF
        elif src_mode == 3:
            b1 = self._fetch8()
            r_hi = (b1 >> 5) & 0x07
            r_lo = (b1 >> 2) & 0x07
            self._step_alu_cycles += 1
            return (((self.get_reg(r_hi) & 0xFFFF) << 16) | (self.get_reg(r_lo) & 0xFFFF)) & 0xFFFFFFFF
        return 0

    def _write_memory(self, addr: int, val: int, ds: int) -> None:
        """
        Запись в память с контролем привилегий (PROT_FAULT при нарушении) и поддержкой бита WWR
        (Wait on Write, бит 16 FREG) и DWR (бит 10 FREG) через 8-битный BIU.
        """
        if not self.can_write_address(addr):
            self._raise_fault(3)  # PROT_FAULT
            return

        if ds == 0:
            self._biu_write8(addr, val & 0xFF, check_wwr=True)
        else:
            self._biu_write16(addr, val & 0xFFFF, check_wwr=True)

    def on_step(self):
        """
        Выборка, сборка опкода и исполнение инструкции через 8-битный BIU.
        Все операции с PC и побайтовые циклы шины выполняются строго детерминированно.
        """
        self._step_bus_cycles = 0
        self._step_wait_cycles = 0
        self._step_alu_cycles = 0

        # Проверка аппаратного сброса на ножке RESET (напрямую PC <- 0x00000000):
        if hasattr(self, "pins") and self.pins.RESET.get() == 1:
            self.on_start()
            self.pins.RESET.set(0)
            self.last_instruction_cycles = 1
            self.last_wait_cycles = 0
            return

        # Сброс строба подтверждения прерывания IA при начале исполнения команд обработчика:
        if hasattr(self, "pins") and self.pins.IA.get() == 1:
            self.pins.IA.set(0)

        # 0a. Немаскируемое аппаратное прерывание RDI (Raw Direct Interrupt, игнорирует MIE):
        if hasattr(self, "pins") and self.pins.RDI.get() == 1 and not (self.freg & (1 << 15)):
            self.pins.RDI.set(0)
            self.pins.IA.set(1)
            if hasattr(self.bus, "_devices_list"):
                for dev in self.bus._devices_list:
                    if hasattr(dev, "on_step"):
                        dev.on_step()
            vec = self.bus.databus & 0x0F if hasattr(self.bus, "databus") else 0
            if self.trigger_irq(vec, force=True):
                total_cycles = max(1, self._step_bus_cycles + self._step_wait_cycles + 1)
                self.last_instruction_cycles = total_cycles
                self.last_wait_cycles = self._step_wait_cycles
                self.cycles += max(0, total_cycles - 1)
                self._update_timers(cycles=total_cycles)
                return

        # 0b. Проверка маскируемого аппаратного запроса прерывания на ножке IRQ:
        if hasattr(self, "pins") and self.pins.IRQ.get() == 1:
            if (self.freg & (1 << 9)) and not (self.freg & (1 << 15)):
                # Аппаратное рукопожатие: строб IA=1 (Interrupt Acknowledge)
                self.pins.IA.set(1)
                # Устройства реагируют на строб IA (клавиатура выдает вектор на шину данных):
                if hasattr(self.bus, "_devices_list"):
                    for dev in self.bus._devices_list:
                        if hasattr(dev, "on_step"):
                            dev.on_step()
                vec = self.bus.databus & 0x0F if hasattr(self.bus, "databus") else 0
                if self.trigger_irq(vec, force=False):
                    total_cycles = max(1, self._step_bus_cycles + self._step_wait_cycles + 1)
                    self.last_instruction_cycles = total_cycles
                    self.last_wait_cycles = self._step_wait_cycles
                    self.cycles += max(0, total_cycles - 1)
                    self._update_timers(cycles=total_cycles)
                    return
            elif not (self.freg & (1 << 15)) and self.trigger_irq(0, force=False):
                total_cycles = max(1, self._step_bus_cycles + self._step_wait_cycles + 1)
                self.last_instruction_cycles = total_cycles
                self.last_wait_cycles = self._step_wait_cycles
                self.cycles += max(0, total_cycles - 1)
                self._update_timers(cycles=total_cycles)
                return

        # 1. Выборка октета 0 через 8-битный BIU:
        self.addressbus = self.pc
        b0 = self._fetch8()
        self.databus = b0

        # [7:3] — Opcode (5 бит), [2:0] — Config / Args (3 бита в первом байте)
        opcode = (b0 >> 3) & 0x1F
        cfg = b0 & 0x07

        # ----------------------------------------------------------------------
        # 0: NOP (1 байт: 1 такт, сброс остаточной защёлки ALU_RESIDUAL)
        # ----------------------------------------------------------------------
        if opcode == 0b00000:
            self.alu_residual = 0

        # ----------------------------------------------------------------------
        # 1: ADD Rd, Rs0, Rs1 (2 байта: 3 такта, Rd = Rs0 + Rs1)
        # ----------------------------------------------------------------------
        elif opcode == 0b00001:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs0 = (b1 >> 5) & 0x07
            rs1 = (b1 >> 2) & 0x07
            val0 = self.get_reg(rs0) & 0xFFFF
            val1 = self.get_reg(rs1) & 0xFFFF
            self.acca, self.accb = val0, val1
            res = val0 + val1
            self.alu_residual = 1 if res > 0xFFFF else 0
            self.set_reg(rd, res & 0xFFFF)
            self._update_add_flags(val0, val1, res)
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 2: SUB Rd, Rs0, Rs1 (2 байта: 3 такта, Rd = Rs0 - Rs1)
        # ----------------------------------------------------------------------
        elif opcode == 0b00010:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs0 = (b1 >> 5) & 0x07
            rs1 = (b1 >> 2) & 0x07
            val0 = self.get_reg(rs0) & 0xFFFF
            val1 = self.get_reg(rs1) & 0xFFFF
            self.acca, self.accb = val0, val1
            res = val0 - val1
            self.alu_residual = 1 if val0 < val1 else 0
            self.set_reg(rd, res & 0xFFFF)
            self._update_sub_flags(val0, val1, res)
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 3: MUL Rd, Rs0, Rs1 (2 байта: 10 тактов = 2 выборки + 8 итераций Radix-4)
        # ----------------------------------------------------------------------
        elif opcode == 0b00011:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs0 = (b1 >> 5) & 0x07
            rs1 = (b1 >> 2) & 0x07
            val0 = self.get_reg(rs0) & 0xFFFF
            val1 = self.get_reg(rs1) & 0xFFFF
            self.acca, self.accb = val0, val1
            low16, high16, alu_cyc = self._alu_mul_radix4(val0, val1)
            self.alu_residual = high16
            self.set_reg(rd, low16)
            self._update_mul_flags(low16, high16)
            self._step_alu_cycles += alu_cyc

        # ----------------------------------------------------------------------
        # 4: DIV Rd, Rs0, Rs1 (2 байта: 18 тактов = 2 выборки + 16 итераций Radix-2)
        # ----------------------------------------------------------------------
        elif opcode == 0b00100:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs0 = (b1 >> 5) & 0x07
            rs1 = (b1 >> 2) & 0x07
            val0 = self.get_reg(rs0) & 0xFFFF
            val1 = self.get_reg(rs1) & 0xFFFF
            self.acca, self.accb = val0, val1
            if val1 == 0:
                self.freg = (self.freg & ~0x07) | (1 << 3) | 1  # EM=1, ZF=1, CF=0, OF=0
                self.alu_residual = 0
                self.set_reg(rd, 0)
                self._step_alu_cycles += 16
                self._raise_fault(1)  # DIV_ZERO -> ISR Vector 1
            else:
                quot, rem, alu_cyc = self._alu_divmod_radix2(val0, val1)
                self.alu_residual = rem
                self.set_reg(rd, quot)
                self._update_divmod_flags(quot)
                self._step_alu_cycles += alu_cyc

        # ----------------------------------------------------------------------
        # 5: LMR (Загрузка в регистр из памяти/непосредственных данных: 2..6 байт)
        #   [2] = DS (0: 8-бит .b, 1: 16-бит .w)
        #   [1:0] = Source (0: imm, 1: [ADDR], 2: [PTREG], 3: [Rh:Rl])
        # ----------------------------------------------------------------------
        elif opcode == 0b00101:
            ds = (cfg >> 2) & 1
            src_mode = cfg & 0b11
            if src_mode == 0:  # Непосредственные данные (3..4 байта)
                b1 = self._fetch8()
                rd = (b1 >> 5) & 0x07
                data = self._fetch8() if ds == 0 else self._fetch16()
                self.set_reg(rd, data & (0xFF if ds == 0 else 0xFFFF))
            elif src_mode == 1:  # [ADDR] (6 байт: опкод + rd + 4 байта addr32)
                b1 = self._fetch8()
                rd = (b1 >> 5) & 0x07
                ea = self._fetch32()
                data = self._biu_read8(ea) if ds == 0 else self._biu_read16(ea)
                self.set_reg(rd, data & (0xFF if ds == 0 else 0xFFFF))
            elif src_mode == 2:  # [PTREG] (2 байта: опкод + rd; автоинкремент при AIP=1)
                b1 = self._fetch8()
                rd = (b1 >> 5) & 0x07
                ea = self.ptreg & 0xFFFFFFFF
                aip = (self.freg >> 12) & 1
                if ds == 0:
                    data = self._biu_read8(ea)
                    if aip:
                        self.ptreg = (self.ptreg + 1) & 0xFFFFFFFF
                else:
                    data = self._biu_read16(ea)
                    if aip:
                        self.ptreg = (self.ptreg + 2) & 0xFFFFFFFF
                self.set_reg(rd, data & (0xFF if ds == 0 else 0xFFFF))
            elif src_mode == 3:  # [Rh:Rl] (2 байта: опкод + Rh:Rl)
                b1 = self._fetch8()
                rd_hi = (b1 >> 5) & 0x07
                rs_lo = (b1 >> 2) & 0x07
                self._step_alu_cycles += 1
                ea = (((self.get_reg(rd_hi) & 0xFFFF) << 16) | (self.get_reg(rs_lo) & 0xFFFF)) & 0xFFFFFFFF
                data = self._biu_read8(ea) if ds == 0 else self._biu_read16(ea)
                self.set_reg(rd_hi, data & (0xFF if ds == 0 else 0xFFFF))

        # ----------------------------------------------------------------------
        # 6: LRM (Запись из регистра/константы в память: 2..6 байт)
        #   [2] = DS (0: 8-бит .b, 1: 16-бит .w)
        #   [1:0] = Source (0: imm в [PTREG], 1: Reg в [ADDR], 2: Reg в [PTREG])
        # ----------------------------------------------------------------------
        elif opcode == 0b00110:
            ds = (cfg >> 2) & 1
            dst_mode = cfg & 0b11
            aip = (self.freg >> 12) & 1
            if dst_mode == 0:  # Непосредственные данные в [PTREG]
                self._fetch8()
                if ds == 0:
                    val = self._fetch8()
                    self._write_memory(self.ptreg, val, 0)
                    if aip:
                        self.ptreg = (self.ptreg + 1) & 0xFFFFFFFF
                else:
                    val = self._fetch16()
                    self._write_memory(self.ptreg, val, 1)
                    if aip:
                        self.ptreg = (self.ptreg + 2) & 0xFFFFFFFF
            elif dst_mode == 1:  # Запись регистра в [ADDR] (6 байт)
                b1 = self._fetch8()
                rs = (b1 >> 5) & 0x07
                val = self.get_reg(rs)
                ea = self._fetch32()
                self._write_memory(ea, val, ds)
            elif dst_mode == 2:  # Запись регистра в [PTREG] (2 байта)
                b1 = self._fetch8()
                rs = (b1 >> 5) & 0x07
                val = self.get_reg(rs)
                self._write_memory(self.ptreg, val, ds)
                if aip:
                    self.ptreg = (self.ptreg + (1 if ds == 0 else 2)) & 0xFFFFFFFF
            else:
                # Режим 0b11 зарезервирован для LRM (ILLEGAL_OP -> Vector 2)
                self._raise_fault(2)

        # ----------------------------------------------------------------------
        # 7: LRR Rd, Rs (2 байта: 3 такта, прямое копирование между РОН)
        # ----------------------------------------------------------------------
        elif opcode == 0b00111:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs = (b1 >> 5) & 0x07
            self.set_reg(rd, self.get_reg(rs))
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 8: CMP Rs0, Rs1 (2 байта: 3 такта, сравнение операндов)
        # ----------------------------------------------------------------------
        elif opcode == 0b01000:
            rs0 = cfg & 0x07
            b1 = self._fetch8()
            rs1 = (b1 >> 5) & 0x07
            val0 = self.get_reg(rs0) & 0xFFFF
            val1 = self.get_reg(rs1) & 0xFFFF
            diff = val0 - val1
            cmp_code = 0b01 if val0 < val1 else (0b10 if val0 == val1 else 0b11)
            # Код сравнения фиксируется в битах [5:4] регистра FREG
            self.freg = (self.freg & ~(0b11 << 4)) | (cmp_code << 4)
            self._update_sub_flags(val0, val1, diff)
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 9: JMP target (1..5 байт: безусловный 32-битный переход)
        # ----------------------------------------------------------------------
        elif opcode == 0b01001:
            src_mode = cfg & 0b11
            target = self._fetch_jump_target(src_mode)
            self.pc = target & 0xFFFFFFFF

        # ----------------------------------------------------------------------
        # 10: JCR cond, target32 (5 байт: 5 тактов, условный переход по CMP)
        # ----------------------------------------------------------------------
        elif opcode == 0b01010:
            inv = (cfg >> 2) & 1
            expected_cmp = cfg & 0b11
            target = self._fetch32()
            actual_cmp = (self.freg >> 4) & 0b11
            take = (actual_cmp == expected_cmp) if inv == 0 else (actual_cmp != expected_cmp)
            if take:
                self.pc = target & 0xFFFFFFFF

        # ----------------------------------------------------------------------
        # 11: JO / JOB (Neg=0) / JNO (Neg=1) (1..5 байт: по флагу OF или CF)
        # ----------------------------------------------------------------------
        elif opcode == 0b01011:
            neg = (cfg >> 2) & 1
            src_mode = cfg & 0b11
            target = self._fetch_jump_target(src_mode)
            has_ovf_or_cf = bool((self.freg & (1 << 2)) or (self.freg & (1 << 1)))
            take = has_ovf_or_cf if neg == 0 else (not has_ovf_or_cf)
            if take:
                self.pc = target & 0xFFFFFFFF

        # ----------------------------------------------------------------------
        # 12: JZ (Neg=0) / JNZ (Neg=1) (1..5 байт: по флагу ZF)
        # ----------------------------------------------------------------------
        elif opcode == 0b01100:
            neg = (cfg >> 2) & 1
            src_mode = cfg & 0b11
            target = self._fetch_jump_target(src_mode)
            is_zero = bool(self.freg & 0x01)
            take = is_zero if neg == 0 else (not is_zero)
            if take:
                self.pc = target & 0xFFFFFFFF

        # ----------------------------------------------------------------------
        # 13: AND Rd, Rs0, Rs1 (2 байта: 3 такта)
        # ----------------------------------------------------------------------
        elif opcode == 0b01101:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs0 = (b1 >> 5) & 0x07
            rs1 = (b1 >> 2) & 0x07
            res = (self.get_reg(rs0) & self.get_reg(rs1)) & 0xFFFF
            self.set_reg(rd, res)
            self._update_logic_flags(res)
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 14: OR Rd, Rs0, Rs1 (2 байта: 3 такта)
        # ----------------------------------------------------------------------
        elif opcode == 0b01110:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs0 = (b1 >> 5) & 0x07
            rs1 = (b1 >> 2) & 0x07
            res = (self.get_reg(rs0) | self.get_reg(rs1)) & 0xFFFF
            self.set_reg(rd, res)
            self._update_logic_flags(res)
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 15: NAND Rd, Rs0, Rs1 (2 байта: 3 такта)
        # ----------------------------------------------------------------------
        elif opcode == 0b01111:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs0 = (b1 >> 5) & 0x07
            rs1 = (b1 >> 2) & 0x07
            res = (~(self.get_reg(rs0) & self.get_reg(rs1))) & 0xFFFF
            self.set_reg(rd, res)
            self._update_logic_flags(res)
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 16: NOR Rd, Rs0, Rs1 (2 байта: 3 такта)
        # ----------------------------------------------------------------------
        elif opcode == 0b10000:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs0 = (b1 >> 5) & 0x07
            rs1 = (b1 >> 2) & 0x07
            res = (~(self.get_reg(rs0) | self.get_reg(rs1))) & 0xFFFF
            self.set_reg(rd, res)
            self._update_logic_flags(res)
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 17: NOT Target, Source (2 байта: 3 такта)
        # ----------------------------------------------------------------------
        elif opcode == 0b10001:
            target = cfg & 0x07
            b1 = self._fetch8()
            source = (b1 >> 5) & 0x07
            res = (~self.get_reg(source)) & 0xFFFF
            self.set_reg(target, res)
            self._update_logic_flags(res)
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 18: XOR Rd, Rs0, Rs1 (2 байта: 3 такта)
        # ----------------------------------------------------------------------
        elif opcode == 0b10010:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs0 = (b1 >> 5) & 0x07
            rs1 = (b1 >> 2) & 0x07
            res = (self.get_reg(rs0) ^ self.get_reg(rs1)) & 0xFFFF
            self.set_reg(rd, res)
            self._update_logic_flags(res)
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 19: XNOR Rd, Rs0, Rs1 (2 байта: 3 такта)
        # ----------------------------------------------------------------------
        elif opcode == 0b10011:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs0 = (b1 >> 5) & 0x07
            rs1 = (b1 >> 2) & 0x07
            res = (~(self.get_reg(rs0) ^ self.get_reg(rs1))) & 0xFFFF
            self.set_reg(rd, res)
            self._update_logic_flags(res)
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 20: INC Rd (1 байт: 2 такта)
        # ----------------------------------------------------------------------
        elif opcode == 0b10100:
            rd = cfg & 0x07
            val = self.get_reg(rd) & 0xFFFF
            res = (val + 1) & 0xFFFF
            self.set_reg(rd, res)
            zf = 1 if res == 0 else 0
            of = 1 if val == 0x7FFF else 0
            self.freg = (self.freg & ~0x05) | (of << 2) | zf
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 21: DEC Rd (1 байт: 2 такта)
        # ----------------------------------------------------------------------
        elif opcode == 0b10101:
            rd = cfg & 0x07
            val = self.get_reg(rd) & 0xFFFF
            res = (val - 1) & 0xFFFF
            self.set_reg(rd, res)
            zf = 1 if res == 0 else 0
            of = 1 if val == 0x8000 else 0
            self.freg = (self.freg & ~0x05) | (of << 2) | zf
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 22: PUSH Rs (1 байт: 3 такта = 1 выборка + 2 байта BIU записи в стек)
        # ----------------------------------------------------------------------
        elif opcode == 0b10110:
            rs = cfg & 0x07
            val = self.get_reg(rs) & 0xFFFF
            next_sp = (self.sreg - 2) & 0xFFFFFFFF
            if not self.can_write_address(next_sp):
                self._raise_fault(3)  # PROT_FAULT
            else:
                self.sreg = next_sp
                self._biu_write16(self.sreg, val)

        # ----------------------------------------------------------------------
        # 23: POP Rd (1 байт: 3 такта = 1 выборка + 2 байта BIU чтения из стека)
        # ----------------------------------------------------------------------
        elif opcode == 0b10111:
            rd = cfg & 0x07
            val = self._biu_read16(self.sreg) & 0xFFFF
            self.sreg = (self.sreg + 2) & 0xFFFFFFFF
            self.set_reg(rd, val)

        # ----------------------------------------------------------------------
        # 24: BSL Rd (1 байт: 2 такта, сдвиг влево на 1 бит)
        # ----------------------------------------------------------------------
        elif opcode == 0b11000:
            rd = cfg & 0x07
            val = self.get_reg(rd) & 0xFFFF
            smod = (self.freg >> 14) & 1
            dbit = (self.freg >> 13) & 1
            ssrc = (self.freg >> 8) & 1
            last_displaced = (val >> 15) & 1
            in_bit = last_displaced if smod == 1 else (dbit if ssrc == 1 else 0)
            res = ((val << 1) | in_bit) & 0xFFFF
            self.set_reg(rd, res)
            # Флаг DBIT (бит 13) и флаг CF (бит 1) фиксируют вытесненный бит:
            self.freg = (self.freg & ~(1 << 13)) | (last_displaced << 13)
            self.freg = (self.freg & ~(1 << 1)) | (last_displaced << 1)
            zf = 1 if res == 0 else 0
            self.freg = (self.freg & ~0x01) | zf
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 25: BSR Rd (1 байт: 2 такта, сдвиг вправо на 1 бит)
        # ----------------------------------------------------------------------
        elif opcode == 0b11001:
            rd = cfg & 0x07
            val = self.get_reg(rd) & 0xFFFF
            smod = (self.freg >> 14) & 1
            dbit = (self.freg >> 13) & 1
            ssrc = (self.freg >> 8) & 1
            last_displaced = val & 1
            in_bit = last_displaced if smod == 1 else (dbit if ssrc == 1 else 0)
            res = (val >> 1) | (in_bit << 15)
            self.set_reg(rd, res)
            self.freg = (self.freg & ~(1 << 13)) | (last_displaced << 13)
            self.freg = (self.freg & ~(1 << 1)) | (last_displaced << 1)
            zf = 1 if res == 0 else 0
            self.freg = (self.freg & ~0x01) | zf
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 26: MSP (2 или 4 байта: 3 или 5 тактов, системные 16-битные ячейки)
        # ----------------------------------------------------------------------
        elif opcode == 0b11010:
            op3 = cfg & 0x07
            reg_id = self._fetch8()

            if op3 == 0b001:  # 001: ldr / ldr7 (2 байта: SYS_REG[reg_id] = R7)
                val16 = self.get_reg(7) & 0xFFFF
                self.write_sys_cell(reg_id, val16)
            elif op3 == 0b010:  # 010: str / str7 (2 байта: R7 = SYS_REG[reg_id])
                val16 = self.read_sys_cell(reg_id)
                self.set_reg(7, val16)
            else:  # 4-байтовые операции с 16-битным immediate (Little-Endian)
                imm16 = self._fetch16()
                if op3 == 0b000:  # 000: ld (SYS_REG[reg_id] = imm16)
                    self.write_sys_cell(reg_id, imm16)
                elif op3 == 0b011:  # 011: and (SYS_REG[reg_id] &= imm16)
                    cur = self.read_sys_cell(reg_id)
                    self.write_sys_cell(reg_id, cur & imm16)
                elif op3 == 0b100:  # 100: or (SYS_REG[reg_id] |= imm16)
                    cur = self.read_sys_cell(reg_id)
                    self.write_sys_cell(reg_id, cur | imm16)
                elif op3 == 0b101:  # 101: xor (SYS_REG[reg_id] ^= imm16)
                    cur = self.read_sys_cell(reg_id)
                    self.write_sys_cell(reg_id, cur ^ imm16)
                elif op3 == 0b110:  # 110: onb (SYS_REG[reg_id] |= imm16)
                    cur = self.read_sys_cell(reg_id)
                    self.write_sys_cell(reg_id, cur | imm16)
                elif op3 == 0b111:  # 111: offb (SYS_REG[reg_id] &= ~imm16)
                    cur = self.read_sys_cell(reg_id)
                    self.write_sys_cell(reg_id, cur & (~imm16 & 0xFFFF))
            self._step_alu_cycles += 1

        # ----------------------------------------------------------------------
        # 27: MOD Rd, Rs0, Rs1 (2 байта: 18 тактов = 2 выборки + 16 итераций Radix-2)
        # ----------------------------------------------------------------------
        elif opcode == 0b11011:
            rd = cfg & 0x07
            b1 = self._fetch8()
            rs0 = (b1 >> 5) & 0x07
            rs1 = (b1 >> 2) & 0x07
            val0 = self.get_reg(rs0) & 0xFFFF
            val1 = self.get_reg(rs1) & 0xFFFF
            self.acca, self.accb = val0, val1
            if val1 == 0:
                self.freg = (self.freg & ~0x07) | (1 << 3) | 1  # EM=1, ZF=1, CF=0, OF=0
                self.alu_residual = 0
                self.set_reg(rd, 0)
                self._step_alu_cycles += 16
                self._raise_fault(1)  # DIV_ZERO -> ISR Vector 1
            else:
                quot, rem, alu_cyc = self._alu_divmod_radix2(val0, val1)
                self.alu_residual = quot
                self.set_reg(rd, rem)
                self._update_divmod_flags(rem)
                self._step_alu_cycles += alu_cyc

        # ----------------------------------------------------------------------
        # 28: INTR / INT / SWI (2 байта: 6 тактов = 2 выборки + 4 байта стека)
        # ----------------------------------------------------------------------
        elif opcode == 0b11100:
            b1 = self._fetch8()
            vec = b1 & 0x0F
            # Сохранение только 32-битного PC в стек SP (SREG) через BIU (4 байта LE):
            self.sreg = (self.sreg - 4) & 0xFFFFFFFF
            self._biu_write32(self.sreg, self.pc & 0xFFFFFFFF)
            self.freg |= (1 << 15)  # INTR = 1
            self.pc = self.vectors[vec] & 0xFFFFFFFF

        # ----------------------------------------------------------------------
        # 29: CALL target (1..5 байт: target fetch + 4 байта BIU стека)
        # ----------------------------------------------------------------------
        elif opcode == 0b11101:
            src_mode = cfg & 0b11
            target = self._fetch_jump_target(src_mode)
            ret_addr = self.pc & 0xFFFFFFFF
            self.sreg = (self.sreg - 4) & 0xFFFFFFFF
            self._biu_write32(self.sreg, ret_addr)
            self.pc = target & 0xFFFFFFFF

        # ----------------------------------------------------------------------
        # 30: RET (1 байт: 5 тактов = 1 выборка + 4 байта BIU чтения из стека)
        # ----------------------------------------------------------------------
        elif opcode == 0b11110:
            ret_addr = self._biu_read32(self.sreg) & 0xFFFFFFFF
            self.sreg = (self.sreg + 4) & 0xFFFFFFFF
            self.pc = ret_addr
            self.freg &= ~(1 << 15)  # сброс бита INTR в FREG

        # ----------------------------------------------------------------------
        # 31: HALT (1 байт: 1 такт, останов)
        # ----------------------------------------------------------------------
        elif opcode == 0b11111:
            if hasattr(self, "pins"):
                self.pins.HALT.set(1)
                self.pins.MREQ.set(0)
                self.pins.RD.set(0)
            self.halt()

        # Точный детерминированный учет аппаратных тактов текущей инструкции:
        # total_cycles = BIU byte transfers + internal ALU microcode iterations + RF wait states
        total_cycles = max(1, self._step_bus_cycles + self._step_alu_cycles + self._step_wait_cycles)
        self.last_instruction_cycles = total_cycles
        self.last_wait_cycles = self._step_wait_cycles
        # BaseCPU.step() уже прибавил 1 базовый такт; доводим self.cycles до точной суммы:
        self.cycles += max(0, total_cycles - 1)
        self._update_timers(cycles=total_cycles)

    def _calculate_instruction_cycles(self, opcode: int, cfg: int) -> int:
        """
        Возвращает строго детерминированное номинальное число тактов инструкции
        (без учета внешних RF wait states), согласованное с 8-битным BIU и
        спецификацией LIM2 Technical Reference Manual Rev 2.1:
          - NOP (0), HALT (31): 1 такт
          - INC (20), DEC (21), BSL (24), BSR (25): 2 такта
          - ADD (1), SUB (2), LRR (7), CMP (8), AND..XNOR (13..19): 3 такта
          - MUL (3): 10 тактов (2 байта BIU + 8 итераций Radix-4)
          - DIV (4), MOD (27): 18 тактов (2 байта BIU + 16 итераций Radix-2)
          - PUSH (22), POP (23): 3 такта (1 выборка + 2 байта стека)
          - LMR (5) / LRM (6): 3..8 тактов по режиму адресации и размеру DS (.b/.w)
          - JMP (9), JO (11), JZ (12): 2..9 тактов по режиму адресации
          - JCR (10): 5 тактов
          - MSP (26): 3 такта (ldr/str) или 5 тактов (imm16)
          - INT (28): 6 тактов (2 выборки + 4 байта PC в стек)
          - CALL (29): 6..13 тактов (адрес перехода + 4 байта PC в стек)
          - RET (30): 5 тактов (1 выборка + 4 байта PC из стека)
        """
        if opcode in (0, 31):  # NOP, HALT
            return 1
        elif opcode in (20, 21, 24, 25):  # INC, DEC, BSL, BSR
            return 2
        elif opcode in (1, 2, 7, 8, 13, 14, 15, 16, 17, 18, 19):  # Базовые 2B ALU / LRR / CMP
            return 3
        elif opcode == 3:  # MUL (Radix-4: 2 fetch + 8 ALU)
            return 10
        elif opcode in (4, 27):  # DIV, MOD (Radix-2: 2 fetch + 16 ALU)
            return 18
        elif opcode in (22, 23):  # PUSH, POP
            return 3
        elif opcode == 5:  # LMR
            ds = (cfg >> 2) & 1
            mode = cfg & 0b11
            data_bytes = 2 if ds else 1
            if mode == 0:
                return 2 + data_bytes  # 3 (.b) / 4 (.w)
            elif mode == 1:
                return 6 + data_bytes  # 7 (.b) / 8 (.w)
            elif mode == 2:
                return 2 + data_bytes  # 3 (.b) / 4 (.w)
            else:
                return 3 + data_bytes  # 4 (.b) / 5 (.w)
        elif opcode == 6:  # LRM
            ds = (cfg >> 2) & 1
            mode = cfg & 0b11
            data_bytes = 2 if ds else 1
            if mode == 0:
                return 2 + 2 * data_bytes  # 4 (.b) / 6 (.w)
            elif mode == 1:
                return 6 + data_bytes      # 7 (.b) / 8 (.w)
            elif mode == 2:
                return 2 + data_bytes      # 3 (.b) / 4 (.w)
            return 2
        elif opcode in (9, 11, 12):  # JMP, JO/JOB/JNO, JZ/JNZ
            mode = cfg & 0b11
            return (5, 9, 2, 3)[mode]
        elif opcode == 10:  # JCR
            return 5
        elif opcode == 26:  # MSP
            op3 = cfg & 0x07
            return 3 if op3 in (0b001, 0b010) else 5
        elif opcode == 28:  # INT
            return 6
        elif opcode == 29:  # CALL
            mode = cfg & 0b11
            return (5, 9, 2, 3)[mode] + 4
        elif opcode == 30:  # RET
            return 5
        return 1

    def _update_timers(self, cycles: int = 1):
        """
        Обновление аппаратных таймеров процессора:
          - T1: 32-битный тактовый up-counter: добавляет cycles.
                При t1_cnt >= t1_match:
                  matches = t1_cnt // t1_match
                  t1_time += matches
                  t1_cnt = t1_cnt % t1_match  (излишек тактів переносится в новый отсчет!)
                  T1_IF = 1, IRQ 12
          - T2: 32-битный периодический down-counter: вычитает cycles.
                При t2_cnt <= 0:
                  излишек (deficit) корректно переносится в перезагруженный счетчик:
                  excess = cycles - old_t2_cnt
                  rem = excess % t2_reload
                  t2_cnt = t2_reload if rem == 0 else (t2_reload - rem)
                  T2_IF = 1, IRQ 13
          - T3: 32-битный разовый (one-shot) down-counter: вычитает cycles.
                При t3_cnt <= cycles:
                  t3_cnt = 0, сброс T3_EN, T3_IF = 1, IRQ 14
          - T4: 16-битный квантователь инструкций: ВСЕГДА декрементирует строго на 1 завершенную инструкцию!
                При t4_cnt == 0:
                  t4_cnt = t4_reload, T4_IF = 1, IRQ 15
        """
        if cycles <= 0:
            cycles = 1

        # 1. Таймер 1 (T1_EN = bit 15 TSR): Up-counter
        if self.tsr & (1 << 15):
            self.t1_cnt = (self.t1_cnt + cycles) & 0xFFFFFFFF
            if self.t1_match > 0 and self.t1_cnt >= self.t1_match:
                matches = self.t1_cnt // self.t1_match
                self.t1_time = (self.t1_time + matches) & 0xFFFFFFFF
                self.t1_cnt = self.t1_cnt % self.t1_match  # Излишек сохраняется в счетчике
                self.tsr |= (1 << 7)  # T1_IF
                if (self.tsr & (1 << 11)) and (self.freg & (1 << 9)) and not (self.freg & (1 << 15)):
                    self.trigger_irq(12)

        # 2. Таймер 2 (T2_EN = bit 14 TSR): Periodic Down-counter
        if self.tsr & (1 << 14):
            if self.t2_reload > 0:
                if self.t2_cnt > cycles:
                    self.t2_cnt -= cycles
                else:
                    excess = cycles - self.t2_cnt
                    rem = excess % self.t2_reload
                    self.t2_cnt = self.t2_reload if rem == 0 else (self.t2_reload - rem)
                    self.tsr |= (1 << 6)  # T2_IF
                    if (self.tsr & (1 << 10)) and (self.freg & (1 << 9)) and not (self.freg & (1 << 15)):
                        self.trigger_irq(13)
            elif self.t2_cnt > 0:
                self.t2_cnt = max(0, self.t2_cnt - cycles)

        # 3. Таймер 3 (T3_EN = bit 13 TSR, разовый / one-shot):
        if self.tsr & (1 << 13):
            if self.t3_cnt > cycles:
                self.t3_cnt -= cycles
            else:
                self.t3_cnt = 0
                self.tsr &= ~(1 << 13)  # Автоматическая остановка: сброс T3_EN
                self.tsr |= (1 << 5)   # T3_IF
                if (self.tsr & (1 << 9)) and (self.freg & (1 << 9)) and not (self.freg & (1 << 15)):
                    self.trigger_irq(14)

        # 4. Таймер 4 (T4_EN = bit 12 TSR, квантователь инструкций):
        # Декрементируется строго на 1 за каждую ЗАВЕРШЕННУЮ инструкцию процессора!
        if self.tsr & (1 << 12):
            if self.t4_cnt > 0:
                self.t4_cnt = (self.t4_cnt - 1) & 0xFFFF
            if self.t4_cnt == 0:
                self.t4_cnt = self.t4_reload & 0xFFFF
                self.tsr |= (1 << 4)  # T4_IF
                if (self.tsr & (1 << 8)) and (self.freg & (1 << 9)) and not (self.freg & (1 << 15)):
                    self.trigger_irq(15)

    def _update_add_flags(self, a: int, b: int, result: int):
        """Флаги для 16-битного сложения: ZF, беззнаковый CF, знаковый OF (доп. код)."""
        res16 = result & 0xFFFF
        zf = 1 if res16 == 0 else 0
        cf = 1 if result > 0xFFFF else 0
        of = 1 if (((a ^ res16) & (b ^ res16) & 0x8000) != 0) else 0
        self.freg = (self.freg & ~0x07) | (of << 2) | (cf << 1) | zf

    def _update_sub_flags(self, a: int, b: int, result: int):
        """Флаги для 16-битного вычитания/сравнения: ZF, заём CF, знаковый OF (доп. код)."""
        res16 = result & 0xFFFF
        zf = 1 if res16 == 0 else 0
        cf = 1 if a < b else 0
        of = 1 if (((a ^ b) & (a ^ res16) & 0x8000) != 0) else 0
        self.freg = (self.freg & ~0x07) | (of << 2) | (cf << 1) | zf

    def _update_mul_flags(self, low16: int, high16: int):
        """Флаги для 16x16 умножения: ZF (младшее слово == 0), CF/OF (переполнение за 16 бит)."""
        zf = 1 if (low16 & 0xFFFF) == 0 else 0
        ovf = 1 if (high16 & 0xFFFF) != 0 else 0
        self.freg = (self.freg & ~0x07) | (ovf << 2) | (ovf << 1) | zf

    def _update_divmod_flags(self, res16: int):
        """Флаги для деления и остатка (DIV/MOD): ZF, сброс CF и OF."""
        zf = 1 if (res16 & 0xFFFF) == 0 else 0
        self.freg = (self.freg & ~0x07) | zf

    def _update_logic_flags(self, res16: int):
        """Флаги для побитовой логики (AND/OR/NAND/NOR/NOT/XOR/XNOR): ZF, CF=0, OF=0."""
        zf = 1 if (res16 & 0xFFFF) == 0 else 0
        self.freg = (self.freg & ~0x07) | zf

    def _update_flags(self, result: int):
        """Универсальный метод обновления ZF, CF, OF (сохранен для совместимости)."""
        zf = 1 if (result & 0xFFFF) == 0 else 0
        cf = 1 if (result > 0xFFFF or result < 0) else 0
        of = 1 if (result > 32767 or result < -32768) else 0
        self.freg = (self.freg & ~0x07) | (of << 2) | (cf << 1) | zf


def create_lim2_cpu(bus: Optional[MemoryBus] = None) -> LIM2CPU:
    """Фабричная функция создания процессора LIM M2."""
    b = bus if bus is not None else MemoryBus()
    cpu = LIM2CPU(name="LIM M2", bus=b)
    return cpu


def main():
    """
    Главная точка входа для запуска симулятора процессора LIM M2.
    Конфигурация 32-битной системной шины (4 ГБ), памяти и устройств ввода-вывода.
    """
    import sys

    bus = MemoryBus()

    # ==============================================================================
    # КАРТА АДРЕСНОГО ПРОСТРАНСТВА LIM M2 (0x00000000 .. 0xFFFFFFFF, 4 ГБ):
    # ==============================================================================
    # 1. СИСТЕМНАЯ ПАМЯТЬ:
    # 0x00000000 .. 0x9FFFFFFF (2.5 ГБ)   : NVM1 — Постоянная память (ROM/NVM) / образ drive.bin
    # 0xA0000000 .. 0xDFFFFFFF (1.0 ГБ)   : RAM1 — Системное ОЗУ (поддерживает latency и ножку RF)
    #
    # 2. ПРОСТРАНСТВО УСТРОЙСТВ И МОНИТОРОВ (0.5 ГБ: 0xE0000000 .. 0xFFFFFFFF):
    #   0xE0000000 .. 0xE000000F (16 Б)   : KBD_POLL — Опросная MMIO клавиатура (DATA, STATUS, COUNT)
    #   0xE0000010 .. 0xE000001F (16 Б)   : KBD_IRQ  — Клавиатура с прерываниями (IRQ1) и рукопожатием IA
    #   0xE0000020 .. 0xE000002F (16 Б)   : UART0    — Последовательный порт
    #   0xE0000030 .. 0xE000003F (16 Б)   : TIMER0   — Внешний аппаратный таймер (IRQ0)
    #   0xE0010000 .. 0xE0011FFF (8 КБ)   : TERM0    — CRT текстовый терминал (80x25 символов)
    #   0xE0100000 .. 0xE01AFFFF (720 КБ) : DISP_24BPP — 600x400 TrueColor монитор (16.7M цветов, 24bpp)
    #   0xE0200000 .. 0xE02E0FFF (922 КБ) : DISP_8BPP  — 1280x720 256-цветный монитор (8bpp, 1 байт/пиксель)
    #
    # 3. БОЛЬШИЕ FULL HD МОНИТОРЫ 1920x1080 (раскомментируйте при необходимости):
    #   0xE1000000 .. 0xE11FA3FF (~2.07 МБ): DISP_FHD_8BPP  — 1920x1080 8bpp (256 цветов)
    #   0xE2000000 .. 0xE25EEC00 (~6.22 МБ): DISP_FHD_24BPP — 1920x1080 24bpp TrueColor (16M цветов)
    # ==============================================================================

    # Опции командной строки:
    ram_latency = 0
    for idx, arg in enumerate(sys.argv):
        if arg in ("-l", "--latency", "--ram-latency") and idx + 1 < len(sys.argv):
            try:
                ram_latency = int(sys.argv[idx + 1], 0)
            except ValueError:
                pass
        elif arg.startswith("--latency=") or arg.startswith("--ram-latency=") or arg.startswith("-l="):
            try:
                ram_latency = int(arg.split("=")[1], 0)
            except ValueError:
                pass

    # 1. Системная память:
    # 2.5 ГБ постоянной памяти (NVM1 / drive.bin)
    bus.attach(RAMDevice(start=0x00000000, end=0x9FFFFFFF, file="drive.bin", persist=True, name="NVM1"))
    # 1.0 ГБ системного ОЗУ (RAM1).
    # Для эмуляции аппаратной задержки отклика памяти задайте latency=N (тактов) и ready_pin="RF":
    bus.attach(RAMDevice(start=0xA0000000, end=0xDFFFFFFF, latency=ram_latency, ready_pin="RF", name="RAM1"))

    # 2. Устройства ввода (Клавиатуры):
    # Версия 1: Обычная опросная MMIO клавиатура:
    bus.attach(KeyboardDevice(start=0xE0000000, name="KBD_POLL"))
    # Версия 2: Клавиатура с аппаратными прерываниями (вектор 1 для IRQ1) и рукопожатием IA:
    bus.attach(IRQKeyboardDevice(start=0xE0000010, vector=1, name="KBD_IRQ"))

    # 3. Базовая периферия (UART и таймер):
    bus.attach(UARTDevice(start=0xE0000020, name="UART0"))
    bus.attach(TimerDevice(start=0xE0000030, name="TIMER0"))

    # 4. Текстовый CRT терминал (80x25 символов = 2000 байт VRAM):
    bus.attach(TextScreenDevice(start=0xE0010000, width=80, height=25, name="TERM0"))

    # 5. Графические мониторы в конце адресного пространства:
    # 600x400 TrueColor 24bpp (16.7 млн цветов, 3 байта на пиксель, 720 000 байт VRAM):
    if Display24bppDevice is not None:
        bus.attach(Display24bppDevice(start=0xE0100000, width=600, height=400, scale=1, gui=False, name="DISP_24BPP"))

    # 1280x720 8bpp (256 цветов, 1 байт на пиксель, 921 600 байт VRAM):
    if Display8bppDevice is not None:
        bus.attach(Display8bppDevice(start=0xE0200000, width=1280, height=720, scale=1, format="3-2-3", gui=False, name="DISP_8BPP"))

    # --------------------------------------------------------------------------
    # 6. БОЛЬШИЕ FULL HD МОНИТОРЫ (1920x1080) — раскомментируйте для подключения:
    # --------------------------------------------------------------------------
    # 1920x1080 8bpp (256 цветов, 1 байт/пиксель, VRAM ~2.07 МБ):
    # bus.attach(Display8bppDevice(start=0xE1000000, width=1920, height=1080, scale=1, format="3-2-3", gui=False, name="DISP_FHD_8BPP"))
    #
    # 1920x1080 24bpp TrueColor (16.7M цветов, 3 байта/пиксель, VRAM ~6.22 МБ):
    # bus.attach(Display24bppDevice(start=0xE2000000, width=1920, height=1080, scale=1, gui=False, name="DISP_FHD_24BPP"))

    cpu = LIM2CPU(bus=bus)
    interactive = "-i" in sys.argv or "--interactive" in sys.argv
    gui = "-g" in sys.argv or "--gui" in sys.argv

    speed = 0.0
    max_steps = None
    for idx, arg in enumerate(sys.argv):
        if arg in ("-s", "--speed", "--delay", "-ss", "--simulation-speed") and idx + 1 < len(sys.argv):
            try:
                speed = float(sys.argv[idx + 1])
            except ValueError:
                pass
        elif arg.startswith("--speed=") or arg.startswith("--delay=") or arg.startswith("-s="):
            try:
                speed = float(arg.split("=")[1])
            except ValueError:
                pass
        elif arg in ("-n", "--steps", "--max-steps") and idx + 1 < len(sys.argv):
            try:
                max_steps = int(sys.argv[idx + 1], 0)
            except ValueError:
                pass
        elif arg.startswith("--steps=") or arg.startswith("-n=") or arg.startswith("--max-steps="):
            try:
                max_steps = int(arg.split("=")[1], 0)
            except ValueError:
                pass

    run_sim(cpu, interactive=interactive, gui=gui, speed=speed, max_steps=max_steps)


if __name__ == "__main__":
    main()
