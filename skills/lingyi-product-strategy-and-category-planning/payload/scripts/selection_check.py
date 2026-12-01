#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
选品策略与品类规划 · 输出自检脚本（selection_check.py）

作用：在交付选品规划报告前，确定性检查两件事，保证输出在不同模型/不同人笔下
仍然结构一致、评分合规、且不泄露敏感信息：

  1. 结构完整性：5 件套章节齐全、爆款评分卡评分在 1–5、有 ABCD 评级、有 P0/P1/P2 且做了取舍
  2. 脱敏自检：是否出现密钥/凭证（FAIL）或疑似 PII（WARN，需人工复核）

用法：
  python3 selection_check.py report.md
  cat report.md | python3 selection_check.py -          # 从 stdin 读
  python3 selection_check.py --text "$(cat report.md)"  # 直接传文本
  python3 selection_check.py report.md --blocklist brands.txt   # 可选：真实品牌名清单，每行一个

退出码：0 = 通过（无 FAIL）；1 = 存在 FAIL。
仅依赖 Python3 标准库。
"""

import argparse
import re
import sys

# 五件套必要章节的判定关键词族（任一命中即视为该章节存在，兼容同义写法）
SECTION_FAMILIES = [
    ("一句话结论", [r"一句话结论", r"^#.*结论"]),
    ("品类角色盘点表", [r"品类角色盘点", r"品类角色", r"角色盘点"]),
    ("选品评估矩阵", [r"选品评估矩阵", r"评估矩阵"]),
    ("商品结构定位表", [r"商品结构定位", r"商品结构", r"结构定位"]),
    ("爆款选品评分卡", [r"爆款选品评分卡", r"爆款.*评分卡", r"评分卡"]),
    ("上新与汰换节奏", [r"上新.*汰换", r"汰换节奏", r"上新与汰换", r"1[-–]2\s*周", r"复盘框架"]),
]

# 商品结构五角色（顺序即 SKILL.md 定位表顺序）
STRUCTURE_ROLES = ["引流款", "利润款", "形象款", "防守款", "活动款", "狙击款"]

# 高置信度密钥/凭证模式（命中即 FAIL）
SECRET_PATTERNS = [
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "私钥文件"),
    (r"sk-[A-Za-z0-9]{20,}", "OpenAI 风格 API Key (sk-)"),
    (r"AKIA[0-9A-Z]{16}", "AWS Access Key (AKIA)"),
    (r"gh[pousr]_[A-Za-z0-9]{36,}", "GitHub Token (gh_)"),
    (r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}", "JWT Token"),
    (r"(?i)bearer\s+[A-Za-z0-9_.-]{20,}", "Bearer Token"),
    (r"(?i)(appsecret|access_token|secret_key|apikey|api_key|密码|密钥|口令)\s*[:=]\s*[\"']?[A-Za-z0-9_\-./+=]{8,}", "疑似硬编码凭证"),
]

# 疑似 PII 模式（命中仅 WARN，需人工复核，避免对正常数值误报）
PII_PATTERNS = [
    (r"(?<!\d)1[3-9]\d{9}(?!\d)", "疑似手机号"),
    (r"(?<!\d)\d{17}[\dXx](?!\d)", "疑似身份证号"),
]


def read_text(args):
    if args.text is not None:
        return args.text
    if args.file == "-" or args.file is None:
        return sys.stdin.read()
    with open(args.file, "r", encoding="utf-8") as f:
        return f.read()


def extract_section(text, heading_patterns):
    """返回第一个匹配某个标题正则的章节正文（到下一个同级或更高级标题前）。"""
    lines = text.splitlines()
    start = None
    level = 0
    for i, ln in enumerate(lines):
        m = re.match(r"^(#{1,6})\s+(.*)", ln)
        if m and any(re.search(p, m.group(2)) for p in heading_patterns):
            start = i + 1
            level = len(m.group(1))
            break
    if start is None:
        return ""
    out = []
    for ln in lines[start:]:
        m = re.match(r"^(#{1,6})\s+", ln)
        if m and len(m.group(1)) <= level:
            break
        out.append(ln)
    return "\n".join(out)


def parse_scorecard_scores(text):
    """从爆款评分卡表行里提取评分数量与越界评分。
    评分卡列为 5 个维度分（1-5 整数）；仅认「裸数字」单元格，避免命中 0.25/4.0 等权重或总分。"""
    section = extract_section(text, [r"爆款选品评分卡", r"爆款.*评分卡", r"评分卡"])
    raw_count = 0
    out_of_range = []
    for line in section.splitlines():
        if "|" not in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        # 评分卡行：候选品 + 5个维度分 + 总分 + 评级，至少 7 列且含 0.xx 权重标记或总分
        if len(cells) < 7:
            continue
        # 跳过表头（含"动销率""权重"等字样）
        if any(k in line for k in ["动销率", "毛利率", "搜索热度", "竞争度", "供应链", "权重", "候选品"]):
            continue
        dim_cells = cells[1:6]  # 5 个维度分
        for c in dim_cells:
            if re.fullmatch(r"[1-5]", c):
                raw_count += 1
            elif re.fullmatch(r"\d+", c) and not c.startswith("0"):
                val = int(c)
                if val > 5:
                    out_of_range.append(val)
    return raw_count, out_of_range


def check(text, blocklist):
    fails, warns, passes = [], [], []

    # 1) 五件套章节完整性
    missing_sections = []
    for name, pats in SECTION_FAMILIES:
        if any(re.search(p, text, re.MULTILINE) for p in pats):
            continue
        missing_sections.append(name)
    if missing_sections:
        fails.append(f"缺少必要章节：{ '、'.join(missing_sections) }")
    else:
        passes.append("五件套章节齐全")

    # 2) 商品结构角色覆盖（至少含引流款/利润款两个核心角色）
    found_roles = [r for r in STRUCTURE_ROLES if r in text]
    if len(found_roles) < 2:
        warns.append(f"商品结构角色仅出现 {found_roles}，建议至少覆盖引流款/利润款/形象款等核心角色")
    else:
        passes.append(f"商品结构角色覆盖 {len(found_roles)} 种（{ '、'.join(found_roles[:4]) }…）")

    # 3) 爆款评分卡评分合规
    raw_count, out_of_range = parse_scorecard_scores(text)
    for val in out_of_range:
        fails.append(f"评分卡出现越界评分 {val}（维度分应在 1–5 整数）")
    if raw_count == 0 and not out_of_range:
        warns.append("未解析到评分卡维度分，请确认评分列格式为「裸数字 1-5」")
    elif raw_count > 0:
        passes.append(f"评分卡维度分均在 1–5（共 {raw_count} 个维度分）")

    # 4) ABCD 评级存在
    grades = [g for g in ["A", "B", "C", "D"] if re.search(rf"\b{g}\b", text) and ("评级" in text or "级" in text)]
    if not grades:
        warns.append("未发现 ABCD 评级标记，请确认评分卡含评级列")
    else:
        passes.append(f"含 ABCD 评级标记（{ '、'.join(grades) }）")

    # 5) 优先级 P0/P1/P2 取舍——只看「上新与汰换节奏」表格行
    items = extract_section(text, [r"上新.*汰换", r"汰换节奏", r"上新与汰换"])
    item_p = {"P0": 0, "P1": 0, "P2": 0}
    for line in items.splitlines():
        if "|" not in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        for c in cells:
            if c in item_p:
                item_p[c] += 1
                break
    total_items = sum(item_p.values())
    p0, p1, p2 = item_p["P0"], item_p["P1"], item_p["P2"]
    if total_items == 0:
        warns.append("上新汰换节奏未解析到 P0/P1/P2 标记，请确认事项表格式")
    elif p0 == 0 and total_items > 0:
        warns.append("上新汰换事项中未见 P0，规划通常应给出最高优先级行动")
    elif total_items >= 4 and (p1 + p2) == 0:
        warns.append(
            f"上新汰换事项可能未做取舍：≥4 个事项全部标为 P0（P0={p0}/P1=0/P2=0）。"
            f"需把次要事项显式降级到 P1/P2，P0 才有意义"
        )
    else:
        passes.append(f"上新汰换事项已做取舍（P0={p0}/P1={p1}/P2={p2}）")

    # 6) 脱敏 —— 密钥（FAIL）
    for pat, label in SECRET_PATTERNS:
        if re.search(pat, text):
            fails.append(f"发现疑似敏感凭证：{label}")
            break
    # 6b) 脱敏 —— PII（WARN）
    for pat, label in PII_PATTERNS:
        if re.search(pat, text):
            warns.append(f"发现{label}，请确认是否需脱敏（可能是真实数据或正常数值）")

    # 7) 可选品牌名黑名单
    if blocklist:
        hit = [b for b in blocklist if b and b in text]
        for b in hit:
            warns.append(f"出现疑似真实品牌/客户名「{b}」，请确认是否需泛化脱敏")

    if not fails and not warns:
        passes.append("脱敏检查未发现密钥/PII")
    elif not fails:
        passes.append("脱敏检查未发现密钥（仅 PII 复核项，见 WARN）")

    return fails, warns, passes


def main():
    ap = argparse.ArgumentParser(description="选品策略与品类规划报告输出自检")
    ap.add_argument("file", nargs="?", default=None, help="报告 Markdown 文件路径；缺省或 '-' 读 stdin")
    ap.add_argument("--text", default=None, help="直接传入报告文本")
    ap.add_argument("--blocklist", default=None, help="可选：真实品牌/客户名清单文件，每行一个")
    args = ap.parse_args()

    if args.file is None and args.text is None:
        args.file = "-"

    blocklist = []
    if args.blocklist:
        try:
            with open(args.blocklist, "r", encoding="utf-8") as f:
                blocklist = [ln.strip() for ln in f if ln.strip()]
        except OSError as e:
            print(f"读取 blocklist 失败：{e}", file=sys.stderr)

    try:
        text = read_text(args)
    except OSError as e:
        print(f"读取输入失败：{e}", file=sys.stderr)
        return 2

    if not text.strip():
        print("输入为空，无可检查内容。", file=sys.stderr)
        return 2

    fails, warns, passes = check(text, blocklist)

    print("== 选品策略与品类规划 · 输出自检 ==")
    for p in passes:
        print(f"[PASS] {p}")
    for w in warns:
        print(f"[WARN] {w}")
    for f in fails:
        print(f"[FAIL] {f}")

    verdict = "PASS" if not fails else "FAIL"
    print(f"== 结果：{verdict}（{len(fails)} FAIL，{len(warns)} WARN）==")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
