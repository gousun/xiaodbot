# spheribot KiCad 原理图工程

由 `tools/kicad/` 生成器从设计数据导出，**KiCad 8 格式**（KiCad 8/9 均可打开）。

## 打开方式

- KiCad → 打开工程 → `kicad/spheribot-main/spheribot-main.kicad_pro` 或
  `kicad/spheribot-driver/spheribot-driver.kicad_pro`
- 两块板 = 两个独立工程（主板 / 驱动子板），与 `plan/hardware-schematic.md` 的双板架构一一对应

## 已验证内容

- 全部 IC/模组引脚号来自 `plan/refs/` 数据手册（BQ24075、ESP32-S3-WROOM-1、ES8311、
  DRV8833、MT3608、TPS562201、AP2112、MAX17048）或 KiCad 官方符号库（PCA9685PW、PAM8302A）
- 网表覆盖校验：每个引脚要么入网、要么显式 `no_connect`（validate.py 强制）
- 板间连接器 J3（主板）↔ J20（子板）16 针逐一比对一致
- S 表达式括号平衡、每根连线均带同点标签

每块板目录下有 `netlist_report.txt`（网络 → 引脚清单），可对照 `plan/hardware-schematic.md` 审核。

## 打样前必须人工核对（已知边界）

1. **封装与实物**：Footprint 字段为推荐值，导入后请在 KiCad 里按采购料号重选/核对
2. **连接器线序**：J1（USB-C 16pin）、J4（GC9A01 模组 1×8）、J5（OV5640 2×8）、
   J21–J26 的针序是设计逻辑序，**必须按实际模组丝印/座子手册核对**
3. **极性件**：二极管/LED（阴阳极）、驻极体 MK1（1=漏/出 2=源/地）、Q1/Q2（SOT-23 1=B 2=E 3=C）
4. 跑一遍 KiCad **ERC**，按报错补 PWR_FLAG / 调整电气类型
5. 布局为生成器自动摆放（功能正确、观感一般），进入 PCB 前按 S2.9 分区要点整理

## 重新生成

```
"$MIMO_PYTHON" tools/kicad/gen.py
"$MIMO_PYTHON" tools/kicad/validate.py
```

设计变更时**先改** `plan/hardware-schematic.md`（唯一事实源）**与** `tools/kicad/design_*.py` 网表，再重新生成。
