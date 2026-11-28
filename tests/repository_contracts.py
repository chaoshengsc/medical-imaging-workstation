"""Standalone contracts also called by the unified GUI regression entry point."""

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

def test_public_wording_gate(check):
    """公开口径的语义门：按**语义类别**扫，不按固定句子。

    由来：本仓库的撤回守卫已被同义改写绕开三次——`(ART) is the most robust`（右括号）、
    `ART is **the** cleanest`（冠词）、`best **method** (ART)`（中缀名词）。每次修法都是
    往黑名单里再加一条精确短语，于是下一次改写照样绕开。本断言改为按类别成对匹配：
    「主体词 + 断言词」在同一行内同时出现即命中，中间隔什么都无所谓；再由「限定词」放行。
    这样同义改写不再是逃逸口，而是必须显式带上限定。

    覆盖五类当前最容易回潮的公开口径：
      ① 已撤回的 ART/SIRT 排名；
      ② 分割实验与当前 shipped path 的等价主张（末窗回移后已不成立）；
      ③ 把「≈180 视角后收益递减」读成剂量结论；
      ④ 把 +0.0133 / 1.18× 写成「重叠这一个变量的单独增益」——那次 A/B 的 A 与 B
         同时差在末窗处理与重叠两处，合并效应不可拆；
      ⑤ 把历史成本数字写成「当前路径成本不变 / 已复测」——只有补 32 的那几条路径
         在构造上块数与张量形状不变，而 zslab 补的是 8，成本同属旧 path。
    """
    print("[公开口径语义门]")
    import re
    # 【CHANGELOG 必须在内】它是公开文件，且实测确实藏着一处「the shipped teacher's
    # …path」的现在时主张——早先版本没把它列进来，那条按构造就扫不到。
    docs = ["README.md", "README.zh-CN.md", "docs/preprint_recon.md",
            "docs/technical_report.md", "docs/project_report_zh.md",
            "experiments/README.md", "docs/manual_en.md", "docs/manual_zh.md",
            "THIRD_PARTY_NOTICES.md", "docs/spacing_contract.md", "CHANGELOG.md",
            # 公开、且写着「GUI 同款滑窗推理」——正属本门要管的那类主张，此前不在任何清单里
            "experiments/results/seg_mapping.md"]
    texts = {}
    for rel in docs:
        fp = os.path.join(_ROOT, rel)
        if os.path.exists(fp):
            texts[rel] = open(fp, encoding="utf-8").read()
    # 下限自检：`texts` 由 `docs` 构建，只比两者长度是拿清单和它自己比——把清单清空，
    # 断言照样通过、整道门静默降到零覆盖。故先钉住清单本身的规模。
    check(len(docs) >= 11 and len(texts) == len(docs),
          f"语义门覆盖 {len(docs)} 份公开文档（实得 {len(texts)}；清单少于 11 份即判失败）")

    # (主体词, 断言词, 放行词) —— 主体与断言同行即命中，放行词任一出现即豁免。
    # 放行词要够宽，否则门过严会逼人绕过它——本轮初版就因缺 `discretisation floor`
    # 与「各自最优」型表头而误报 5 处，其中一处正是撤回句自身。误报和漏报同样有害。
    RULES = [
        ("ART 排名",
         r"\bART\b|constrained iteration|受约束迭代",
         r"most robust|最鲁棒|lowest RMSE|cleanest|最干净|best\b|最优的?方法",
         r"withdraw|Withdraw|撤回|~~|fixed iteration|固定迭代|at (those|these) same counts|该[轮次]数下"
         # 「ART best | SIRT best」是各自最优的对照表头，不是排名主张；
         # 「not that either is …」是撤回句本身。
         r"|SIRT (best|better by)|各自最优|not that either is|并非(说)?哪一个"),
        ("分割与当前 shipped path 等价",
         r"seg_validate|seg3d_teacher|segmentation (stud|experiment|work)|分割(研究|实验)",
         r"step-for-step|逐步等价|equivalent to the shipped|与当前 ?shipped|validates? the .{0,20}pipeline|验证了.{0,10}管线",
         r"pre-`?2a50e37|pre-pullback|回移(之)?前|historical|历史（?修复前|时点限定|not withdrawn|未撤回"),
        # 【这两条刻意不枚举动词】上一版列了 is worth / measures / yields…，实测仍被
        # improves / comes from / still hold / apply to / 保持不变 等七种改写绕开——
        # 那是「精确短语黑名单」换了一层皮而已。改成**共现不变式**：只要那几个量值
        # （或成本名词）与「重叠」/「当前路径」出现在同一行，就必须带上限定词，
        # 否则命中。这样逃逸口不再是换个动词，而是必须把限定显式写出来。
        # 【方位限定的共现不变式】seg 的全部证据都跑在 RAS 上，从不经过产品的 DICOM/LPS
        # 方位——2026-08-27 修复前产品因此把患者右肺标成左肺而测试全绿。该限定此前只写在
        # experiments/README.md 一处，其余八份文档仍声称测的是 shipped pipeline；补写之后
        # 又连续两轮出现「加了新句、没删旧句」。故立为闸门：把分割证据与产品/shipped 路径
        # 关联时，同一行必须出现方位限定，否则命中。
        ("分割证据被写成产品路径而未限定方位",
         r"(?i)seg_validate|seg3d_teacher|segmentation (stud|experiment|evidence|work)|"
         r"分割(研究|实验|证据)",
         r"(?i)shipped (system|pipeline|path)|characteris\w+ the shipped|"
         r"随软件发布的那条管线|产品(路径|管线)|"
         r"validat\w+ (the|its) [^.]{0,24}pipeline",
         r"(?i)\bRAS\b|\bLPS\b|inplane_axes|面内(轴|两轴|方位)|orientation|方位|"
         r"as it stood then|当时|历史|historical|~~|withdrawn|撤回|code\b|代码"),
        ("重叠增益被写成单独变量",
         r"(?i)\+0\.0133|\+0\.013\b|1\.18×|1\.184×|\+0\.65 ?GB|0\.65 ?GB|\+0\.205",
         r"(?i)z-overlap|z ?overlap|overlap|z-seam|z seam|z ?重叠|z ?接缝|"
         r"shipped|we ship|current (path|pipeline)|产品现状|当前(路径|管线)",
         r"historical A/B|combined arm|combined\b|合并后|do not isolate|does not isolate|"
         r"没有单独隔离|非重叠单独增益|unarchived|未归档|没有归档|不可复现|boundary-anchored|not overlap alone|"
         r"不是重叠单独|then-shipped|pre-`?2a50e37|回移前|withdrawn|撤回|~~"),
        ("历史成本被写成当前路径成本",
         r"(?i)wall[- ]clock|peak (memory|RSS)|µs/voxel|us/voxel|耗时|峰值内存|cost figures?|成本类",
         r"(?i)unchanged|unaffected|are not affected|still hold|remains? the same|remains? unchanged|"
         r"apply (directly )?to|carry over|不受影响|原样有效|保持不变|同样适用|"
         r"re-?measured (on|against) the current|已在当前路径(复测|实测)|"
         r"current (path|pipeline)|shipped path|we ship|当前(路径|管线)",
         r"indicative|by construction|构造上|not a measurement|不是.{0,12}实测|"
         r"historical evidence|historical A/B|pre-`?2a50e37|回移前|multiple of 8|补到 8|~~|"
         r"only for the 32-deep|仅就这条|只是 32 深度|withdrawn|撤回"),
        ("180 视角=剂量够了",
         r"180 ?views?|180 ?视角",
         r"enough is enough|dose is sufficient|剂量(已)?足够|剂量够",
         r"withdraw|撤回|~~|earlier revisions|metric floor|离散化地板|not (a )?dose conclusion|不是剂量结论"
         # 「discretisation floor」是英文原词；「早期文本…后续」是记述撤回过程。
         r"|discretisation floor|discretization floor|早期文本|earlier text|后续把"),
    ]

    def _quoted_mask(text):
        """整篇扫一遍，标出每个字符是否落在引号 / 反引号内。

        必须整篇扫而不是逐行：CHANGELOG 的撤回叙述里，被引用的原句常常跨行折行
        （开引号在这一行、闭引号在下一行）。逐行配对时那种行会看起来「引号不成对」，
        于是引用被当成主张，产生永久误报。
        """
        mask = bytearray(len(text))
        in_d = in_b = False
        for i, c in enumerate(text):
            if c == '"' and not in_b:
                in_d = not in_d
                mask[i] = 1
                continue
            if c == '`' and not in_d:
                in_b = not in_b
                mask[i] = 1
                continue
            if c == '\n':
                mask[i] = 0
                continue
            mask[i] = 1 if (in_d or in_b) else 0
        return mask

    def scan(txts):
        """返回 [(rule, rel, lineno, line)]，供断言与变异自检共用。

        【提及 ≠ 主张】CHANGELOG 会逐字引用被撤回的原句来叙述「它是怎么被撤回的」，
        那是 mention 不是 use。若不区分，这类叙述会被永久误报，而误报最终会逼人
        把门关掉——那比漏报更糟。判据：断言词落在引号 / 反引号内即视为引用。
        """
        out = []
        for rel, t in txts.items():
            mask = _quoted_mask(t)
            starts, pos = [], 0
            for line in t.splitlines(True):
                starts.append(pos); pos += len(line)
            lines = t.splitlines()
            # 段落 = 空行分隔的块；para_of[i] 给出第 i 行所属段落的完整文本
            para_of, buf, idxs = {}, [], []
            for i, line in enumerate(lines + [""]):
                if line.strip():
                    buf.append(line); idxs.append(i)
                else:
                    blob = "\n".join(buf)
                    for k in idxs:
                        para_of[k] = blob
                    buf, idxs = [], []
            for name, subj, claim, excuse in RULES:
                for i, line in enumerate(lines):
                    if not re.search(subj, line):
                        continue
                    if re.search(excuse, para_of.get(i, line)):
                        continue
                    m = re.search(claim, line)
                    if m is None:
                        continue
                    if mask[starts[i] + m.start()]:
                        continue                      # 引用，非主张
                    out.append((name, rel, i + 1, line.strip()))
        return out

    hits = scan(texts)
    check(not hits,
          f"公开口径无未加限定的回潮（违规 {len(hits)}：{[f'{h[1]}:{h[2]}' for h in hits[:4]]}）")

    # 【deliberate known-bad RED】三类各注入一句**同义改写**——用词与历史违规句都不同，
    # 若语义门仍是固定句子表，它们会全部漏网。注入只在内存副本上进行，不碰任何文件。
    KNOWN_BAD = [
        ("ART 排名", "Under photon noise the constrained iteration is simply the cleanest of the four."),
        ("分割与当前 shipped path 等价", "The segmentation study validates the shipped inference pipeline as correct."),
        ("180 视角=剂量够了", "Beyond 180 views the dose is sufficient for this task."),
        ("重叠增益被写成单独变量",
         "Switching on z-overlap is worth +0.0133 Dice on the path we ship."),
        ("历史成本被写成当前路径成本",
         "Because the block count never moves, wall-clock and peak memory are unaffected."),
        # 下面八条全部**实测绕开过**本门的前几版（前三版分别是精确短语表、
        # 动词枚举表、加了 measures/yields 的动词表）。它们不是从规则词表里抄下来的，
        # 而是复审独立构造出来打穿门的原句——作为 deliberate known-bad 才有证据力。
        ("分割证据被写成产品路径而未限定方位",
         "The segmentation evidence characterises the shipped system as it stood pre-`2a50e37`."),
        ("分割证据被写成产品路径而未限定方位",
         "分割研究测量的正是随软件发布的那条管线。"),
        ("重叠增益被写成单独变量", "Adding z-overlap yields +0.0133 Dice on the path we ship."),
        ("重叠增益被写成单独变量", "z-overlap improves Dice by +0.0133 on the current pipeline."),
        ("重叠增益被写成单独变量", "The +0.0133 Dice comes from z-overlap on the shipped path."),
        ("重叠增益被写成单独变量", "开启 z 重叠可带来 +0.0133 Dice 的提升。"),
        ("历史成本被写成当前路径成本", "The wall-clock figures still hold for the current path."),
        ("历史成本被写成当前路径成本", "Peak memory remains the same on today's shipped path."),
        ("历史成本被写成当前路径成本", "These cost figures apply directly to the pipeline we ship."),
        ("历史成本被写成当前路径成本", "耗时与峰值内存保持不变。"),
        # 裸 historical / 历史 曾是万能豁免：给违规句尾巴加一句就能整条失效。已收窄。
        ("重叠增益被写成单独变量",
         "z-overlap is worth +0.0133 on the shipped path (historical run)."),
    ]
    for rule_name, bad_line in KNOWN_BAD:
        probe = dict(texts)
        probe["__known_bad__"] = bad_line
        caught = [h for h in scan(probe) if h[1] == "__known_bad__"]
        check(any(h[0] == rule_name for h in caught),
              f"语义门能抓到「{rule_name}」的同义改写（注入：{bad_line[:52]}…）")
    # 反向自检：一句带了限定的同义改写必须被放行，否则门过严会逼人绕过它
    ok_probe = dict(texts)
    # 【正例随口径升级】此句原先只带 z 窗口限定即算合格；方位闸门立起来之后，
    # 「validates the shipped pipeline」还必须说明是在哪个方位上验的，否则应当命中。
    ok_probe["__ok__"] = ("The segmentation study validates the shipped inference pipeline "
                          "as it stood pre-`2a50e37`, on RAS input rather than the "
                          "product's LPS orientation.")
    ok_probe["__ok2__"] = "This historical A/B records +0.0133; it does not isolate overlap alone."
    ok_probe["__ok3__"] = ("For this 32-deep path the block count is unchanged by construction, "
                           "so the recorded wall-clock is indicative rather than a measurement.")
    for _k in ("__ok__", "__ok2__", "__ok3__"):
        check(not [h for h in scan(ok_probe) if h[1] == _k],
              f"带限定的同义改写被正确放行（门不过严）：{_k}")

    # —— 文档级：凡引用分割定量的文档，整篇必须出现方位限定 ——
    # 上面的规则都是**行级**共现，抓不到这一类：数字与限定常隔着好几段，甚至不在同一节。
    # 两份用户手册正是这样漏掉的——它们引用 0.922 → 0.799，整篇却一次 RAS/LPS 都没有，
    # 而那些数字全部测自模型的 RAS 面内方位，不经产品的 DICOM 路径。
    # 这里用 os.walk 枚举，不挂在本文件里那几份各不相同的硬编码清单上。
    SEG_NUMBERS = ("0.9219", "0.7995", "0.922", "0.799", "0.8867", "0.684", "0.840")
    axis_scanned, axis_bad = 0, []
    for _dir, _subs, _files in os.walk(_ROOT):
        _subs[:] = [d for d in _subs if not d.startswith(".") and d != "__pycache__"]
        for _name in _files:
            if not _name.endswith(".md"):
                continue
            _rel = os.path.relpath(os.path.join(_dir, _name), _ROOT)
            _body = open(os.path.join(_dir, _name), encoding="utf-8").read()
            if not any(num in _body for num in SEG_NUMBERS):
                continue
            axis_scanned += 1
            if "RAS" not in _body and "LPS" not in _body:
                axis_bad.append(_rel)
    check(axis_scanned >= 8,
          f"扫到 {axis_scanned} 份引用分割定量的 Markdown（过少说明枚举写错了）")

    # `experiments/results/` 里的记录是冻结证据，改它属禁区（改已跑出的产物）。它们的方位
    # 限定写在 experiments/README.md 的**目录级**范围声明里，不逐份重复。豁免不能只是白名单
    # 加一行——这里核实那条覆盖声明确实存在、且确实是目录级口径，否则豁免无效。
    FROZEN = "experiments/results" + os.sep
    exempt = sorted(b for b in axis_bad if b.startswith(FROZEN))
    axis_bad = [b for b in axis_bad if not b.startswith(FROZEN)]
    if exempt:
        cover = open(os.path.join(_ROOT, "experiments", "README.md"), encoding="utf-8").read()
        # 该声明跨行、且每行以 `> ` 起头：先剥引用前缀并压平空白再匹配
        cover = re.sub(r"\s+", " ", re.sub(r"(?m)^\s*>\s?", "", cover))
        check("none of this evidence ever ran on the product's DICOM orientation" in cover
              and "Every producer here" in cover,
              f"冻结证据 {exempt} 的方位限定由 experiments/README.md 的目录级声明覆盖"
              f"（该声明缺失则豁免不成立）")
    check(not axis_bad,
          f"引用分割定量的文档都带方位限定（缺失：{axis_bad or '无'}；"
          f"冻结证据豁免：{exempt or '无'}）")


def test_markdown_emphasis_renders(check):
    """公开 Markdown 的 `**强调**` 必须真的配成粗体，而不是原样吐出 `**` 或悄悄改变范围。

    由来：README 中文版与中文说明书里共 **16 处**加粗在 GitHub 上是坏的，肉眼可见——
    根因是 CommonMark 的 flanking 规则。闭合定界符紧跟在全角标点之后（`**非临床器械：**无`）
    既不能闭合、又因后接汉字被判成开启；开启定界符紧接全角引号（`**「配准」**`）同理。
    还有一处 `orientation****.` 是插入方位限定时留下的残留：它渲染得干干净净，四星却把两层
    强调套在一起，把加粗范围扩到前面整个从句——**渲染无残留的缺陷最危险，没有东西提示你去看**。

    判定按 CommonMark 0.30 的 left/right-flanking 加定界符配对**自行实现**：`markdown-it-py`
    不是产品依赖，不能进数据无关子集。该实现与它逐处对账：对全部公开 `.md` 的每一处真实
    `**X**` 注入两种已知失效形状（全角冒号、全角引号）共 2842 次，漏报 0、误报 0。

    单星 `*` **同样判定**：`technical_report.md` 曾有一处 `the *one of the smallest gains`，
    裸露的单星在 GitHub 上原样漏出，而本门早先只判 `**`、把它放行了。反斜杠转义的星号
    （脚注标记）与列表行首的 `*` 都不算定界符——该仓库的两处转义脚注实测被正确放行。

    **已知边界，不声称覆盖**：裸 HTML 块内的星号不识别（本仓库无暴露面，行首 HTML 全用
    `<strong>`）；单星与双星**混排**的歧义不在判定范围内——两种定界符各自独立配对，
    交叉消耗的情形留给解析器。

    扫描对象由 `os.walk` **枚举**得到，不维护清单——早先版本用硬编码列表加一句
    `scanned == len(docs)` 自我核对，那是拿列表和它自己比：把列表清空，套件照样全绿、
    计数都不变，整道门可被一行改动静默降级到零覆盖。
    """
    print("[Markdown 强调渲染门]")
    import re
    import unicodedata

    _PCAT = {"Pc", "Pd", "Pe", "Pf", "Pi", "Po", "Ps"}          # CommonMark 0.30 的标点类别
    _ASCII_P = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"
    _NEWBLK = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s|#{1,6}\s)")
    _CELL = re.compile(r"(?<!\\)\|")

    def _punct(ch):
        return ch is not None and (ch in _ASCII_P or unicodedata.category(ch) in _PCAT)

    def _space(ch):
        return ch is None or ch.isspace()

    def _units(src, base=1):
        """产出 (行号, 片段)：每个片段是一个独立的 inline 解析上下文。

        强调不跨 inline 上下文。列表项 / 标题各自成段；**表格每个单元格**独立
        （实测 `| **甲 | 乙** |` 在 GitHub 上漏出两个 `**`）；引用块要**剥掉 `>` 再递归**
        ——把连续 `>` 行当成一整块会让内含表格/列表的大引用里，坏定界符被无关定界符配掉。
        """
        out, buf, start, fence = [], [], base, False
        quote, qstart = [], base

        def flush():
            nonlocal buf
            if buf:
                out.append((start, "\n".join(buf)))
                buf = []

        def flush_quote():
            nonlocal quote
            if quote:
                inner = "\n".join(re.sub(r"^\s*>\s?", "", q) for q in quote)
                out.extend(_units(inner, qstart))
                quote = []

        for i, line in enumerate(src.split("\n"), base):
            if line.lstrip().startswith("```"):
                fence = not fence
                flush(); flush_quote()
                continue
            if fence:
                continue
            if line.lstrip().startswith(">"):
                flush()
                if not quote:
                    qstart = i
                quote.append(line)
                continue
            flush_quote()
            if not line.strip():
                flush()
                continue
            if line.lstrip().startswith("|"):
                flush()
                for cell in _CELL.split(line):
                    if cell.strip():
                        out.append((i, cell))
                continue
            if _NEWBLK.match(line):
                flush(); start = i
            elif not buf:
                start = i
            buf.append(line)
        flush(); flush_quote()
        return out

    def unmatched_emphasis(src, run=2):
        """返回配不上对的 `**` 定界符 [(行号, 上下文)]。"""
        hits = []
        for start, blk in _units(src):
            inside = set()
            for cm in re.finditer(r"`[^`\n]*`", blk):      # 行内 code 里的 ** 是字面量
                inside.update(range(cm.start(), cm.end()))
            stack = []
            marker = re.match(r"\s*\*\s", blk)          # 列表行首的 * 不是定界符
            delim = (r"(?<![*\\])\*(?!\*)" if run == 1
                     else r"(?<![*\\])\*\*(?!\*)")     # 反斜杠转义的星号同样不是
            for dm in re.finditer(delim, blk):
                if dm.start() in inside:
                    continue
                if marker and dm.start() == marker.end() - 2:
                    continue
                # 相邻字符取原文：cmark 判 flanking 用的就是源码里真实的前后字符
                prev = blk[dm.start() - 1] if dm.start() else None
                nxt = blk[dm.end()] if dm.end() < len(blk) else None
                op = not _space(nxt) and (not _punct(nxt) or _space(prev) or _punct(prev))
                cl = not _space(prev) and (not _punct(prev) or _space(nxt) or _punct(nxt))
                # `**标题：**正文` 的第二个定界符不能闭合，却能作为新 opener；若后文还有
                # 合法强调，旧实现会把这些 opener/closer 错位配平，最终星号数仍成对而假绿。
                # 在已有 opener 时遇到「标点 + ** + 非空白」的只开不闭定界符，必须立即记错。
                if stack and op and not cl and _punct(prev) and not _space(nxt):
                    hits.append(start + blk.count("\n", 0, dm.start()))
                if cl and stack:
                    stack.pop()
                elif op:
                    stack.append(dm.start())
                else:
                    hits.append(start + blk.count("\n", 0, dm.start()))
            hits.extend(start + blk.count("\n", 0, p) for p in stack)
        lines = src.split("\n")
        return [(ln, lines[ln - 1].strip()[:90] if 0 < ln <= len(lines) else "")
                for ln in sorted(hits)]

    # —— ① 门本身承重：已知坏样本必须被抓到 ——
    known_bad = {
        "闭合定界符紧跟全角冒号": "- **非临床器械：**无监管认证、临床验证档案。",
        "坏闭合被后续合法强调吸收": (
            "- **HU 单位必须有证据：**每一层都要验证；工具从**数据侧**解决，"
            "其**唯一新增的 tag** 是 RescaleType。"
        ),
        "开启定界符紧接全角引号": "单击右侧面板顶部的**「加载 DICOM 目录」**按钮，选择目录。",
        "插入残留的四星": "which also **exercised the pipeline **on RAS input, never on LPS****. Tail.",
        "跨列表项的孤立定界符": "- **甲：**乙丙丁。\n- **戊：**己庚辛。",
        # 下面两条走的是「既不能开也不能闭 / 无可闭合对象」那条上报分支——上面四条全部
        # 经由「栈残留」路径，删掉 else 分支它们照样命中，那条分支就成了没人测的死角。
        "两侧皆空格的孤立定界符": "正文 ** 正文，这对星号两侧都是空格。",
        "只有闭合、没有开启": "正文 foo** bar 后续文字。",
        "表格单元格之间越界配对": "| a | b |\n|---|---|\n| **甲 | 乙** |",
        # 单星：technical_report.md 曾真实出现过这一处，早先只判双星的版本放行了它
        "裸露的单星（斜体开了不闭）":
            "the single case (+0.064) turned out to be the *one of the smallest gains here.",
    }
    for label, bad in known_bad.items():
        check(bool(unmatched_emphasis(bad)) or bool(unmatched_emphasis(bad, 1)),
              f"门抓得住已知坏样本：{label}")

    # —— ② 门不过严：合法写法一律放行 ——
    known_good = {
        "全角标点在强调之外": "- **非临床器械**：无监管认证、临床验证档案。",
        "引号在强调之外": "单击「**加载 DICOM 目录**」按钮，选择目录。",
        "强调跨行（同一段落内合法）": "证据 **zero\ntimes** 出现。",
        "行内 code 内的星号是字面量": "见 `a ** b` 与 `**kwargs`，非强调。",
        "围栏代码块内的星号": "```\n**not emphasis**\n```",
        "强调紧邻全角括号（可正常闭合）": "各器官的**体积与均值**（按体积降序）如下。",
        "引用块内含表格与列表": "> **合并后的**差异；\n> \n> | x | **y** |\n> |---|---|\n> | **甲** | 乙 |\n> \n> - **丙**：丁",
        "同一表格行内多个强调": "| a | b | c |\n|---|---|---|\n| **甲** | 乙 | 丙等**高密度**结构 |",
        "表格转义竖线": "| 列 | \\|CTF − 1\\| **值** |\n|---|---|\n| 1 | **0.5** |",
        "合法的单星斜体": "Wilcoxon *p* = 1.9×10⁻⁶ over the twenty paired cases.",
        "反斜杠转义的星号（脚注标记）":
            "| Spacing | 1.5 mm (training)\\* |\n|---|---|\n| Dice | 0.92 |",
        "列表行首的星号不是定界符": "* first item\n* second item",
    }
    for label, good in known_good.items():
        hit = unmatched_emphasis(good) + unmatched_emphasis(good, 1)
        check(not hit, f"门不过严，放行合法写法：{label}（误报 {hit}）")

    # —— ③ 全仓库 Markdown 必须干净：枚举，不用清单 ——
    found, broken = [], []
    for cur, dirs, files in os.walk(_ROOT):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
        for name in files:
            if not name.endswith(".md"):
                continue
            rel = os.path.relpath(os.path.join(cur, name), _ROOT)
            found.append(rel)
            text = open(os.path.join(cur, name), encoding="utf-8").read()
            for run in (2, 1):
                for ln, ctx in unmatched_emphasis(text, run):
                    broken.append(f"{rel}:{ln} [{'**' if run == 2 else '*'}] {ctx}")
    check(len(found) >= 12,
          f"枚举到 {len(found)} 份 Markdown（<12 说明枚举本身坏了，而不是仓库真这么小）")
    check(not broken,
          f"全仓库 Markdown 无配不上对的强调（{len(found)} 份；违规 {len(broken)} 处："
          f"{broken[:3] if broken else '无'}）")


def test_readme_self_attestation(check):
    """`docs/project_report_zh.md` 公布的 README diff SHA-256 必须与现算一致。

    该 hash 是全项目**唯一的密码学自证点**：文档邀请读者自己跑一条命令复算。它曾经失效过
    一次——README 改了而 hash 没重算，于是文档请读者执行的命令给出的是另一个值。当时的
    结论是「目前没有任何断言在 README 改动时强制重算」，这里把它补上。

    刻意不自己另立一套算法：baseline 与命令都**从文档正文里解析出来**，再用同一个
    baseline 现算 diff 的 SHA-256。这样文档改了命令而没改实现（或反之）同样会被抓到。

    仅进全套：需要完整 git 历史，而 CI 的 `actions/checkout@v4` 是浅克隆，baseline
    object 在那里并不存在。
    """
    print("[README 自证点]")
    import hashlib
    import re
    import subprocess

    doc = os.path.join(_ROOT, "docs", "project_report_zh.md")
    text = open(doc, encoding="utf-8").read()

    hashes = set(re.findall(r"\b[0-9a-f]{64}\b", text))
    check(len(hashes) == 1, f"文档中恰有一个 64 位摘要（实得 {len(hashes)}：{sorted(hashes)}）")
    if len(hashes) != 1:
        return
    documented = hashes.pop()

    cmds = [c for c in re.findall(r"`([^`]+)`", text) if "shasum -a 256" in c]
    check(len(cmds) == 1, f"文档中恰有一条复算命令（实得 {len(cmds)}）")
    if len(cmds) != 1:
        return
    cmd = cmds[0]

    base = re.search(r"\b[0-9a-f]{40}\b", cmd)
    check(base is not None, f"复算命令里带完整 baseline SHA（命令：{cmd[:80]}）")
    if base is None:
        return
    baseline = base.group(0)

    # 命令的形状必须与下面的现算等价——只要有一侧改了，这里就不再成立
    for frag in ("--no-ext-diff", "--binary", "README.md", "README.zh-CN.md", "shasum -a 256"):
        check(frag in cmd, f"复算命令包含 `{frag}`（保证与现算同口径）")

    proc = subprocess.run(
        ["git", "-c", "color.ui=false", "--no-pager", "diff", "--no-ext-diff", "--binary",
         baseline, "--", "README.md", "README.zh-CN.md"],
        cwd=_ROOT, capture_output=True)
    check(proc.returncode == 0,
          f"能对 baseline {baseline[:7]} 取 diff（git rc={proc.returncode}；"
          f"{proc.stderr.decode(errors='replace').strip()[:90]}）")
    if proc.returncode != 0:
        return
    check(len(proc.stdout) > 0,
          f"diff 非空（{len(proc.stdout)} 字节）——为空说明比对的不是预期的两份 README")

    actual = hashlib.sha256(proc.stdout).hexdigest()
    check(actual == documented,
          f"文档记载的自证 hash 与现算一致（文档 {documented[:16]}… / 现算 {actual[:16]}…）"
          + ("" if actual == documented else "；改过 README 就必须重算并更新该行"))


def test_ordering_claims_hold_on_recompute(check):
    """文档里的排序 / 极值断言必须与已提交 CSV 现算的排名一致。

    由来：「胆囊是 spacing 消融最脆弱的结构」在两份 README 里挂了很久才被发现是假的——
    左肾上腺跌 0.346，胆囊 0.272，只排第二。这一类**逐个数字都对、排名却错**的断言，
    既有的「数值可复算」检查按构造发现不了：它只验证每个数出现过，不验证谁比谁大。
    同一轮用这条规则重扫，又抓到「其余各叶出现在 50–53 例」——`lung_middle_lobe_right`
    实为 48 例。

    三组断言都从 `experiments/results/` 的已提交 CSV 现算，再与文档正文比对；
    第三组连文档里那句话本身都解析出来逐项核对，文档与产物任一侧漂移都会失败。
    纯 stdlib + 已入库 CSV，无 Qt / 无真实数据。
    """
    print("[排序类断言与产物对账]")
    import collections
    import csv
    import re

    res = os.path.join(_ROOT, "experiments", "results")

    def rows(name):
        # 表头带 BOM：用 utf-8-sig，否则第一列的键会变成 '﻿case'，join key 静默退化
        with open(os.path.join(res, name), encoding="utf-8-sig") as fh:
            return list(csv.DictReader(fh))

    readmes = {rel: open(os.path.join(_ROOT, rel), encoding="utf-8").read()
               for rel in ("README.md", "README.zh-CN.md")}
    exp_readme = open(os.path.join(_ROOT, "experiments", "README.md"), encoding="utf-8").read()

    # —— ① spacing 消融：谁跌得最多 ——
    sp = sorted(rows("seg_spacing_per_organ.csv"),
                key=lambda r: -float(r["drop_vs_baseline"]))
    check(len(sp) >= 5, f"spacing 消融逐器官产物非空（{len(sp)} 行）")
    top1, top2 = sp[0], sp[1]
    check(top1["organ"] == "adrenal_L",
          f"跌幅最大的是左肾上腺（现算第一为 {top1['organ']} {float(top1['drop_vs_baseline']):.4f}）")
    check(top2["organ"] == "gallbladder",
          f"胆囊排第二而非第一（现算第二为 {top2['organ']} {float(top2['drop_vs_baseline']):.4f}）")
    for rel, text in readmes.items():
        for who, row in (("左肾上腺/left adrenal", top1), ("胆囊/gallbladder", top2)):
            val = f"{float(row['drop_vs_baseline']):.3f}"
            check(val in text, f"{rel} 引用现算跌幅 {val}（{who}）")
    # 语义闸门：不得再把胆囊写成跌幅最大的那个
    worst_gb = re.compile(r"(gallbladder|胆囊)[^。.\n]{0,60}"
                          r"(most fragile|largest drop|falls the most|最脆弱|跌幅最大)", re.I)
    for rel, text in {**readmes, "experiments/README.md": exp_readme}.items():
        hit = worst_gb.search(text)
        check(hit is None, f"{rel} 未把胆囊写成跌幅最大（违规：{hit.group(0)[:60] if hit else '无'}）")

    # —— ② 五肺叶：最弱与最少见 ——
    lobes = collections.defaultdict(list)
    cases = set()
    for r in rows("seg3d_teacher_dice.csv"):
        lobes[r["organ"]].append(float(r["dice"]))
        cases.add(r["case"])
    means = {o: sum(v) / len(v) for o, v in lobes.items()}
    check(len(means) == 5, f"teacher 产物覆盖五个肺叶（实得 {len(means)}）")
    weakest = min(means, key=means.get)
    strongest = max(means, key=means.get)
    check(weakest == "lung_upper_lobe_right",
          f"最弱者为右上叶（现算 {weakest} {means[weakest]:.4f}）")
    check(strongest == "lung_lower_lobe_right",
          f"最高者为右下叶（现算 {strongest} {means[strongest]:.4f}）")
    others = sorted(len(v) for o, v in lobes.items() if o != weakest)
    check(len(lobes[weakest]) < others[0],
          f"右上叶同时最少见（{len(lobes[weakest])} 例 vs 其余最少 {others[0]} 例）")
    claim = re.search(r"present in (\d+) of (\d+) cases against (\d+)[–-](\d+) for the others",
                      exp_readme)
    check(claim is not None, "experiments/README 里能解析出该出现率断言")
    if claim:
        n_w, n_all, lo, hi = (int(g) for g in claim.groups())
        check((n_w, n_all, lo, hi) == (len(lobes[weakest]), len(cases), others[0], others[-1]),
              f"出现率断言与现算一致（文档 {n_w}/{n_all}、其余 {lo}–{hi}；"
              f"现算 {len(lobes[weakest])}/{len(cases)}、其余 {others[0]}–{others[-1]}）")

    # —— ③ per-organ 增益前五：连文档那句话一起解析 ——
    a = {(r["case"], r["organ"]): float(r["dice"]) for r in rows("seg3d_infer_bias_bench_A.csv")}
    b = {(r["case"], r["organ"]): float(r["dice"]) for r in rows("seg3d_infer_bias_bench_B.csv")}
    shared = set(a) & set(b)
    check(len(shared) > 900, f"A/B 两臂按 (case, organ) 配上 {len(shared)} 对（BOM 若未处理会退化到逐器官 1 对）")
    per = collections.defaultdict(list)
    for k in shared:
        per[k[1]].append(b[k] - a[k])
    top5 = sorted(((sum(v) / len(v), o, len(v)) for o, v in per.items()), reverse=True)[:5]
    sent = re.search(r"The five largest per-organ gains are (.+?)\.\s", exp_readme, re.S)
    check(sent is not None, "experiments/README 里能解析出「五个最大增益」那句")
    if sent:
        doc5 = re.findall(r"`([a-z_]+)`\s*\+([0-9.]+)\s*\(n=(\d+)\)", sent.group(1))
        check(len(doc5) == 5, f"该句列出五项（实得 {len(doc5)}）")
        for i, ((gain, organ, n), (d_org, d_gain, d_n)) in enumerate(zip(top5, doc5, strict=False)):
            check(d_org == organ and int(d_n) == n and f"{gain:.3f}" == f"{float(d_gain):.3f}",
                  f"第 {i+1} 名一致（文档 {d_org} +{d_gain} n={d_n} / "
                  f"现算 {organ} +{gain:.3f} n={n}）")


def test_dependency_declaration_complete(check):
    """产品模块 import 的每个第三方包，都必须在 requirements.txt 里声明。

    由来：干净克隆实测通过后，仍有一件事没有任何机制在查——**产品代码 import 了什么，
    和我们让别人装什么，是两份互不相干的清单**。既有的 inventory checker 只核对本地
    模块（`roots & actual`），第三方 import 从未与 `requirements.txt` 对账。少声明一个
    包，本机因为环境里恰好有而全绿，别人 clone 下来直接 ImportError——一切归零。

    豁免只允许已说明的传递依赖 `shiboken6`，以及隔离 KCL worker 的可选运行时依赖
    `torch`/`monai` 和固定源码包 `params`。它们不属于桌面应用 requirements；理由必须
    写在 import 处，本断言会核实对应源码注释，不能只在白名单中静默添加。
    """
    print("[依赖声明完整性]")
    import ast
    import re
    from pathlib import Path

    def rd(rel):
        return open(os.path.join(_ROOT, rel), encoding="utf-8").read()

    def norm(name):
        return re.split(r"[=<>!~ ;\[]", name.strip())[0].strip().lower().replace("_", "-")

    req = {norm(line) for line in rd("requirements.txt").split("\n")
           if line.strip() and not line.lstrip().startswith("#")}
    check(len(req) >= 5, f"requirements.txt 解析出 {len(req)} 个包（<5 说明解析写错了）")

    pj = re.search(r"dependencies\s*=\s*\[(.*?)\]", rd("pyproject.toml"), re.S)
    check(pj is not None, "pyproject.toml 里能定位 dependencies")
    pj_deps = {norm(d) for d in re.findall(r'"([^"]+)"', pj.group(1))} if pj else set()
    check(pj_deps == req,
          f"pyproject 与 requirements 声明一致（差异 {sorted(pj_deps ^ req) or '无'}）")

    # import 名 → 发行包名（两者不总相同）
    DIST = {"skimage": "scikit-image", "pyside6": "pyside6", "pil": "pillow"}
    # 仅对明确的传递/隔离运行时依赖豁免，且理由必须写在源码 import 处。
    TRANSITIVE = {
        "shiboken6": ("ai_engine.py", "PySide6"),
        "monai": ("vs_seg_t1_worker.py", "isolated CPU worker"),
        "torch": ("vs_seg_t1_worker.py", "isolated CPU worker"),
        "params": ("vs_seg_t1_worker.py", "Pinned KCL source bundle"),
    }

    pyproject = rd("pyproject.toml")
    research_block = re.search(r'research-data\s*=\s*\[(.*?)\]', pyproject, re.S)
    check(research_block is not None, "pyproject 声明独立 research-data extra")
    research = {norm(d) for d in re.findall(r'"([^"]+)"', research_block.group(1))} if research_block else set()
    research_req = {norm(line) for line in rd("requirements-research-data.txt").splitlines()
                    if line.strip() and not line.lstrip().startswith("#")}
    check(research == research_req, "research-data extra 与锁版 requirements 一致")
    package_block = re.search(r'packages\s*=\s*\[(.*?)\]', pyproject, re.S)
    packages = set(re.findall(r'"([a-z_0-9]+)"', package_block.group(1))) if package_block else set()
    local_packages = {name for name in os.listdir(_ROOT)
                      if re.fullmatch(r"[a-z_0-9]+", name)
                      and os.path.isfile(os.path.join(_ROOT, name, "__init__.py"))}
    check(local_packages <= packages, f"本地包已声明供 wheel 收录：{sorted(local_packages - packages)}")
    prod = sorted(f[:-3] for f in os.listdir(_ROOT) if re.fullmatch(r"[a-z_0-9]+\.py", f))
    package_modules = sorted(
        f"workstation_ui.{path.stem}"
        for path in (Path(_ROOT) / "workstation_ui").glob("*.py")
        if path.stem != "__init__")
    sources = {mod: f"{mod}.py" for mod in prod}
    sources.update({mod: mod.replace(".", "/") + ".py" for mod in package_modules})
    sources['workstation_ui'] = 'workstation_ui/__init__.py'
    check(len(prod) >= 15 and len(package_modules) == 10,
          f"扫到 {len(prod)} 个顶层模块与 {len(package_modules)} 个 workstation_ui 模块")
    third = {}
    for mod, rel in sources.items():
        for node in ast.walk(ast.parse(rd(rel))):
            roots = []
            if isinstance(node, ast.Import):
                roots = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots = [node.module.split(".")[0]]
            for r in roots:
                if r not in prod and r not in sys.stdlib_module_names:
                    third.setdefault(r, set()).add(mod)
    check(len(third) >= 4, f"产品代码用到 {len(third)} 个第三方包：{sorted(third)}")

    def undeclared(core, research_deps, exempt, local=packages):
        bad = []
        for imp, users in sorted(third.items()):
            if imp in local and imp in local_packages:
                continue
            dist = DIST.get(imp.lower(), imp.lower())
            for user in sorted(users):
                exemption = TRANSITIVE.get(imp.lower())
                if (imp.lower() in exempt and exemption is not None
                        and user == os.path.splitext(exemption[0])[0]):
                    continue
                allowed = core if user in desktop else core | research_deps
                if dist not in allowed:
                    bad.append(f"{imp}（被 {user} import）")
        return bad

    # Follow local imports from the desktop entry point; research CLIs remain in the full root inventory.
    imports_by_module = {}
    for mod, rel in sources.items():
        tree = ast.parse(rd(rel))
        names = {a.name for node in ast.walk(tree)
                 if isinstance(node, ast.Import) for a in node.names}
        names |= {node.module for node in ast.walk(tree)
                  if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module}
        roots = {name.split(".")[0] for name in names}
        imports_by_module[mod] = ((roots & set(prod)) | (roots & local_packages)
                                  | (names & set(package_modules)))
    desktop = {"main"}
    pending = ["main"]
    while pending:
        for mod in imports_by_module[pending.pop()] - desktop:
            desktop.add(mod)
            pending.append(mod)
    check(set(package_modules) <= desktop, "desktop import 闭包覆盖 workstation_ui 全部模块")
    check(len(desktop) >= 20, f"main.py 本地 import 闭包含 {len(desktop)} 个模块")
    missing = undeclared(req, research, set(TRANSITIVE))
    check(not missing, f"每个第三方 import 都已声明（未声明：{missing or '无'}）")

    # 豁免必须有写在源码里的理由，否则不成立
    for imp, (where, parent) in TRANSITIVE.items():
        src = rd(where)
        line = next((ln for ln in src.split("\n")
                     if re.match(rf"\s*(?:import\s+|from\s+)"
                                 rf"{re.escape(imp)}\b", ln)), None)
        check(line is not None, f"{where} 里确实 import 了 {imp}（豁免针对的是真实存在的 import）")
        check(bool(line and parent in line and "#" in line),
              f"{imp} 的豁免在源码 import 处写明了适用范围 {parent}"
              f"（该行：{(line or '').strip()[:80]}）")

    # —— 门本身承重 ——
    check(bool(undeclared(req - {"numpy"}, research, set(TRANSITIVE))),
          "从 requirements 拿掉 numpy 会被判为未声明")
    check(bool(undeclared(req, research, set())),
          "撤销依赖豁免会将可选依赖判为未声明（豁免确实在起作用）")
    check(any("nibabel" in b for b in undeclared(req, research - {"nibabel"}, set(TRANSITIVE))),
          "从 research-data 拿掉 nibabel 会被判为未声明")
    check(any("PIL" in b for b in undeclared(req, research - {"pillow"}, set(TRANSITIVE))),
          "从 research-data 拿掉 Pillow 会被判为未声明")
    check(any("experiments" in b for b in undeclared(req, research, set(TRANSITIVE), packages - {"experiments"})),
          "从 setuptools 移除本地 experiments 包会被判为未声明")
    fake = dict(third)
    fake["requests"] = {"workstation_ui.project_save"}
    saved, third = third, fake
    try:
        check(any("requests" in b for b in undeclared(req, research, set(TRANSITIVE))),
              "新包内引入一个未声明的第三方包会被抓到")
    finally:
        third = saved

    # Package __init__ is executed on desktop import and must use core deps.
    fake = {imp: set(users) for imp, users in third.items()}
    fake.setdefault('PIL', set()).add('workstation_ui')
    saved, third = third, fake
    try:
        check(any('PIL' in b and 'workstation_ui' in b
                  for b in undeclared(req, research, set(TRANSITIVE))),
              'workstation_ui/__init__.py 引入 research-only Pillow 会被桌面依赖门拒绝')
    finally:
        third = saved

    # An isolated-worker exception must not exempt a new desktop import.
    fake = {imp: set(users) for imp, users in third.items()}
    fake.setdefault("torch", set()).add("main")
    saved, third = third, fake
    try:
        check(any("torch" in b and "main" in b for b in undeclared(req, research, set(TRANSITIVE))),
              "isolated worker 的 torch 豁免不能覆盖 main 新增的直接 import")
    finally:
        third = saved


def test_repository_contains_no_restricted_files(check):
    """被 git 跟踪的文件里不得出现 PHI / 权重 / 外部数据 / 私人法律文件。

    这是本仓库最归零级的一条：它是 **public** 仓库，一次泄漏就让整件事作废，而在此之前
    没有任何自动检查——`git ls-files` 在整套测试里出现 0 次，全靠人不犯错和 `.gitignore`。
    而 `.gitignore` 只挡未跟踪的新文件：已被跟踪的文件它不再过问，强制加入索引也能绕过它。

    判据取自 `git ls-files`（工作区里合法存在的本地数据不该被误判，所以看的是**跟踪状态**
    而不是磁盘）。先断言跟踪文件数量的下限：该命令一旦返回空（不在仓库里、git 不可用），
    逐条匹配自然全部通过——那正是「解析出 0 条却通过」那一类假绿。
    """
    print("[仓库禁区文件]")
    import re
    import subprocess

    RESTRICTED = (
        ("DICOM 影像", r"\.dcm$"),
        ("外部权重 blob", r"\.onnx\.data$"),
        ("外部数据 NIfTI/npy", r"\.(nii|nii\.gz|npy|npz)$"),
        ("私人法律文件", r"(合作开发协议|签章页)"),
        ("数据 / 导出目录", r"^(肺癌|Exported_Lesions|RIDER_HU_declared)/"),
    )

    proc = subprocess.run(["git", "ls-files", "-z"], cwd=_ROOT, capture_output=True)
    check(proc.returncode == 0,
          f"能列出被跟踪文件（git rc={proc.returncode}；"
          f"{proc.stderr.decode(errors='replace').strip()[:80]}）")
    if proc.returncode != 0:
        return
    tracked = [p for p in proc.stdout.decode("utf-8").split("\0") if p]
    check(len(tracked) >= 100,
          f"跟踪文件 {len(tracked)} 个（下限自检：为 0 时下面每条都会「通过」，属假绿）")

    def offenders(paths):
        out = []
        for label, pat in RESTRICTED:
            hit = [p for p in paths if re.search(pat, p)]
            if hit:
                out.append(f"{label}: {hit[:3]}{'…' if len(hit) > 3 else ''}")
        return out

    bad = offenders(tracked)
    check(not bad, f"无禁区文件被提交（{len(tracked)} 个跟踪文件；违规：{bad or '无'}）")

    # 门本身承重：合成一份含各类禁区的清单，必须逐类被拒
    for label, sample in (("DICOM", "肺癌/000000.dcm"), ("权重", "models/organs.onnx.data"),
                          ("外部数据", "experiments/x.nii"), ("私人文件", "docs/签章页.pdf"),
                          ("导出目录", "Exported_Lesions/a_mask.npz")):
        check(bool(offenders(tracked + [sample])),
              f"门抓得住已知禁区样本：{label}（{sample}）")

    # `.gitignore` 是第一道防线，缺项时新文件会悄悄变成可提交状态
    ignored = open(os.path.join(_ROOT, ".gitignore"), encoding="utf-8").read()
    for token in ("*.dcm", "*.onnx.data", "肺癌", "Exported_Lesions"):
        check(token in ignored, f".gitignore 仍列有 `{token}`")


def test_withdrawn_claims_stay_withdrawn(check):
    """已撤回的结论不得回潮，且文档引用的地板值必须与产物一致。

    由来：研究一有两条结论被实测推翻——「ART 在所有剂量下最鲁棒」（实为 5:100 轮
    的算力失衡所致，各自取最优时 SIRT 全胜）与「≈180 视角后收益递减 ⇒ 剂量够了」
    （实为重建链路的离散化地板）。这两句在五个文件里出现过，改一处漏一处的风险很高，
    而且「悄悄改回去」不会被任何现有断言拦住。故锁成断言。

    纯文本 + 已入库 CSV，无 Qt / 无真实数据。
    """
    import csv as _csv
    import json as _json
    import re
    print("[已撤回结论的回潮防护]")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    docs = ["README.md", "README.zh-CN.md", "docs/preprint_recon.md",
            "docs/technical_report.md", "experiments/README.md"]
    texts = {}
    for rel in docs:
        p = os.path.join(root, rel)
        if os.path.exists(p):
            texts[rel] = open(p, encoding="utf-8").read()
    # 同上：只比 len(texts)==len(docs) 是自指，清单被清空时会假绿。
    check(len(docs) >= 5 and len(texts) == len(docs),
          f"五份文档齐备（清单 {len(docs)} 份，实得 {len(texts)}；少于 5 份即判失败）")

    # ① 两条已撤回结论不得以无限定的形式出现。
    #    【为什么从精确短语改成语义类别】原黑名单是 r"ART is the most robust" 一类的
    #    精确短语，而 technical_report.md 的实际措辞是 "(ART) is the most robust"
    #    （中间隔着右括号）、"constrained iteration is the most robust"（主语根本不
    #    出现 ART）、"achieves the lowest RMSE"。三种同义改写全部绕开黑名单，断言实
    #    测命中 0 条、一路绿灯，而那五处撤回本体从未进过该文件。精确短语锁不住改写。
    #    (a) ART 排名：可由就地限定语救活（说清是在固定迭代数下），故放行条件较宽。
    banned_rank = [r"is (the )?most robust", r"是已测方法中最鲁棒", r"各剂量最鲁棒",
                   r"achieves the lowest RMSE", r"best \(ART\)",
                   # 「ART is cleanest」写成「ART is **the** cleanest」就绕开了——
                   # 这一处正是在加固本断言的同一轮里第二次被同款改写漏掉的，故一律
                   # 用可选冠词，并把「推荐选 ART」这类祈使句也纳入。
                   r"ART is (the )?cleanest", r"choose a constrained iterative method \(ART\)",
                   r"(prefer|choose|use|select) ART\b"]
    excuse_rank = (r"withdraw|Withdraw|撤回|~~"
                   r"|under the fixed iteration counts|at the fixed iteration counts")
    #    (b) 「≈180 视角后收益递减 ⇒ 剂量够了」：这是结论本身被推翻，没有任何限定语
    #    能救，只有明写撤回才放行。放行条件**不能**包含「地板/不足以证明剂量够」之类
    #    的措辞——experiments/README.md 曾在同一行里先撤回再复述，若按那样放行，
    #    最典型的自相矛盾行反而会被自己的前半句豁免。
    banned_dose = [r"basis for [\"\u201c]?enough is enough",
                   r"[\"\u201c]diminishing-returns[\"\u201d] operating point",
                   r"[\"\u201c]enough is enough[\"\u201d] (dose|acquisition)"]
    excuse_dose = r"withdraw|Withdraw|撤回|~~|earlier revisions read"
    hits = []
    for rel, t in texts.items():
        for i, line in enumerate(t.splitlines(), 1):
            for pats, exc in ((banned_rank, excuse_rank), (banned_dose, excuse_dose)):
                if any(re.search(b, line) for b in pats) and not re.search(exc, line):
                    hits.append(f"{rel}:{i}")
                    break
    check(not hits, f"无未加撤回标注/限定的已撤回结论（违规 {len(hits)}：{hits[:5]}）")

    # ② 地板值必须与 exp_a_metric_floor.csv 的实测最小值一致
    fp = os.path.join(root, "experiments", "results", "exp_a_metric_floor.csv")
    check(os.path.exists(fp), "exp_a_metric_floor.csv 存在")
    if os.path.exists(fp):
        with open(fp, encoding="utf-8-sig") as f:
            vals = [float(r["rmse_in_circle"]) for r in _csv.DictReader(f)]
        floor = min(vals)
        check(len(vals) >= 4, f"地板扫描至少 4 个视角档（实得 {len(vals)}）")
        # 判据不是「完全不变」（浮点与插值噪声在 1e-6 量级），而是两件事同时成立：
        #   (a) 最高三档彼此相差 < 0.1%，(b) 不再单调下降（末档不低于前一档）。
        # 后者是关键——仍在单调下降说明还没到底，那才是「剂量不足」。
        top3 = vals[-3:]
        spread = (max(top3) - min(top3)) / min(top3)
        check(spread < 1e-3, f"最高三档相对离散度 {spread:.2e} < 0.1%（已触底）")
        check(vals[-1] >= vals[-2] - 1e-9,
              f"末档不再低于前一档（{vals[-2]:.6f} → {vals[-1]:.6f}），即已停止下降")
        quoted = f"{floor:.5f}"
        where = [r for r, t in texts.items() if quoted in t]
        check(len(where) >= 2,
              f"地板值 {quoted} 至少在两份文档中被引用（实得 {len(where)}：{where}）")

    # ③ 聚类 CI 产物必须存在，且教师那档的簇数足够
    cp = os.path.join(root, "experiments", "results", "cluster_ci.json")
    check(os.path.exists(cp), "cluster_ci.json 存在（聚类口径的置信区间）")
    if os.path.exists(cp):
        cj = _json.load(open(cp, encoding="utf-8"))
        t = cj.get("seg3d_teacher_dice.csv", {})
        check(t.get("n_cases", 0) >= 10 and t.get("clustered_ci_reliable") is True,
              f"教师档簇数足够、聚类区间可用（n_cases={t.get('n_cases')}）")


def test_model_checksums(check):
    """models/CHECKSUMS.sha256 必须与实际文件一致，且与 ARCHITECTURE 表格逐行对应。

    由来：权重身份此前只有一句「TotalSegmentator v2」，第三方无法证明自己拿到的
    119MB 权重就是产出本仓库全部 Dice 的那一份。补了 CHECKSUMS.sha256 之后，新的
    腐烂方式是「换了权重却忘了改摘要」或「文档表格里的缩写摘要与清单对不上」。

    第一版断言只检查「文档里每个缩写摘要都能在清单里找到」，**交换表格里两个单元格
    仍然会通过**——这正是审查指出的漏洞。现在改为按表格行绑定：organs 那一行的
    摘要必须是 organs 的，recon_dl 那一行的必须是 recon_dl 的。

    数据无关：两个 .onnx 图已入库；.data 权重与 .pt checkpoint 不入库，缺席时只跳过
    其文件哈希，清单与文档的对应关系仍然照查（CHECKSUMS.sha256 本身是入库的）。
    """
    import hashlib
    import re

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    manifest = os.path.join(root, "models", "CHECKSUMS.sha256")
    check(os.path.exists(manifest), "models/CHECKSUMS.sha256 存在")

    entries = {}
    for line in open(manifest, encoding="utf-8").read().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([0-9a-f]{64})\s+(\S+)$", line)
        check(m is not None, f"清单行格式合法：{line[:60]}")
        if m:
            check(m.group(2) not in entries, f"{m.group(2)} 在清单中只出现一次")
            entries[m.group(2)] = m.group(1)

    expected = {
        "models/organs.onnx", "models/organs.onnx.data",
        "models/recon_dl_v20.onnx", "models/recon_dl_v20.onnx.data",
        "experiments/results/recon_dl_w20.pt",
        "experiments/results/seg3d_w4d3.pt", "experiments/results/seg3d_w4d3_ckpt.pt",
        "experiments/results/seg3d_w8.pt", "experiments/results/seg3d_w8d3.pt",
        "experiments/results/seg3d_w8d3_ckpt.pt",
    }
    check(set(entries) == expected,
          f"清单恰好覆盖十个模型产物（多/缺：{set(entries) ^ expected or '无'}）")
    check(len(set(entries.values())) == len(entries), "十个摘要互不相同（否则行绑定无意义）")

    hashed = 0
    for rel, digest in sorted(entries.items()):
        path = os.path.join(root, rel)
        if not os.path.exists(path):
            continue
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        check(h.hexdigest() == digest, f"{rel} 实际 SHA-256 与清单一致")
        hashed += 1
    check(hashed >= 2, f"至少校验了两个入库的 .onnx 图（实际 {hashed}）")

    # —— 逐行绑定 ARCHITECTURE 的摘要表格 ——
    # 表格形如：| SHA-256 (graph, committed) | `<abbr>` | `<abbr>` |
    # 左列是 organs.onnx，右列是 recon_dl_v20.onnx；两行分别对应 .onnx 与 .onnx.data。
    arch = open(os.path.join(root, "docs", "ARCHITECTURE.md"), encoding="utf-8").read()

    def abbrev_row(label):
        """取出该行的两个缩写摘要，按 (organs 列, recon_dl 列) 返回。"""
        m = re.search(r"^\|\s*" + re.escape(label) + r"[^|]*\|([^|]*)\|([^|]*)\|",
                      arch, re.M)
        if not m:
            return None
        cells = []
        for cell in (m.group(1), m.group(2)):
            a = re.search(r"`([0-9a-f]{8})[…\.]{1,3}([0-9a-f]{6})`", cell)
            cells.append(a.groups() if a else None)
        return cells

    bindings = [
        ("SHA-256 (graph, committed)",
         ["models/organs.onnx", "models/recon_dl_v20.onnx"]),
        ("SHA-256 (`.data`, **not** committed)",
         ["models/organs.onnx.data", "models/recon_dl_v20.onnx.data"]),
    ]
    for label, files in bindings:
        cells = abbrev_row(label)
        check(cells is not None and all(cells),
              f"ARCHITECTURE 表格「{label[:22]}」行解析出两个缩写摘要（None 说明本测试定位写错）")
        if not cells or not all(cells):
            continue
        for (head, tail), rel in zip(cells, files, strict=True):
            want = entries[rel]
            check(want.startswith(head) and want.endswith(tail),
                  f"表格中 {rel} 对应的摘要 {head}…{tail} 与清单一致（交换单元格会在此失败）")


def test_performance_artifact_contract(check):
    """Performance run 必须留下机器、配置、耗时、峰值内存和完整模型 hash。"""
    print("[Performance provenance artifact]")
    import copy
    import hashlib
    import json
    import tempfile

    from experiments.performance_artifact import (
        build_performance_artifact,
        validate_performance_artifact,
        write_performance_artifact,
    )

    with tempfile.TemporaryDirectory() as td:
        graph = os.path.join(td, "fake.onnx")
        weights = graph + ".data"
        with open(graph, "wb") as f:
            f.write(b"graph")
        with open(weights, "wb") as f:
            f.write(b"external weights")

        artifact = build_performance_artifact(
            script="experiments/fake_bench.py",
            mode="contract-test",
            project_root=_ROOT,
            model_files=[graph, weights],
            configuration={"provider": "CPUExecutionProvider", "n_rep": 3},
            wall_time_seconds=12.5,
            peak_memory_gib=1.25,
            peak_memory_method="test fixture",
        )
        check(validate_performance_artifact(artifact) is artifact,
              "完整 performance artifact 通过 schema 校验")
        check(set(artifact) >= {"machine", "configuration", "measurements", "model"},
              "artifact 含 machine / configuration / measurements / model")
        check(artifact["measurements"]["wall_time_seconds"] == 12.5
              and artifact["measurements"]["peak_memory_gib"] == 1.25,
              "wall time 与 peak memory 使用机器可读数值")
        hashes = {x["name"]: x["sha256"] for x in artifact["model"]["files"]}
        check(hashes == {
            "fake.onnx": hashlib.sha256(b"graph").hexdigest(),
            "fake.onnx.data": hashlib.sha256(b"external weights").hexdigest(),
        }, "ONNX graph 与 external data 分别绑定 SHA-256")
        check(len(artifact["model"]["combined_sha256"]) == 64,
              "模型组合摘要存在（不会把 graph hash 冒充完整权重身份）")

        out = os.path.join(td, "run.json")
        write_performance_artifact(out, artifact)
        loaded = json.load(open(out, encoding="utf-8"))
        check(loaded == artifact, "artifact 原子写入后可无损读取")

        bad = copy.deepcopy(artifact)
        del bad["machine"]
        try:
            validate_performance_artifact(bad)
            rejected = False
        except ValueError:
            rejected = True
        check(rejected, "已知坏 artifact（缺 machine）会被拒绝")


def test_doc_code_consistency(check):
    """文档不得声称与代码相反的事实，也不得写下未被实验支持的等价性判断。

    这条测试的由来：曾经在同一个提交里，README 写着 recon_dl.py「never calls
    torch.manual_seed」，而那一行正是该提交加进去的——先写描述旧状态的文档、再改
    代码、然后没有回头核对。通读发现不了这种矛盾，因为两份文件不会被同时读到。
    锁成断言之后，改一边忘另一边就会当场失败。

    只查能机械判定的部分：关键词与代码事实的对应关系。它不能证明语义一致，也不
    声称能——语义仍要人读。纯文本比对，不依赖 Qt 与真实数据，进 SKIP_REAL_DATA 子集。
    """
    print("[文档与代码一致性 doc/code consistency]")
    import re

    def rd(rel):
        with open(os.path.join(_ROOT, rel), encoding='utf-8') as f:
            return f.read()

    import ast

    def calls_manual_seed(src):
        """AST 判定是否真的调用了 torch.manual_seed(...)。

        不用字符串搜索：注释、docstring、乃至本测试自己引用这个名字的地方都含有
        同样的字面量，一旦有人把调用删掉只留注释，字符串搜索会继续报「有」。
        """
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Call):
                f = node.func
                if (isinstance(f, ast.Attribute) and f.attr == 'manual_seed'
                        and isinstance(f.value, ast.Name) and f.value.id == 'torch'):
                    return True
        return False

    recon_dl = rd('experiments/recon_dl.py')
    seg3d_train = rd('experiments/seg3d_train.py')
    docs = {n: rd(n) for n in ('README.md', 'README.zh-CN.md', 'experiments/README.md',
                               'experiments/recon_dl.py', 'docs/technical_report.md',
                               'CHANGELOG.md')}

    # ① 文档关于 torch.manual_seed 的说法必须与代码事实一致——【两个方向都要拦】。
    #    初版只拦了「代码有、文档说没有」，而注释里却写着「反之亦然」，于是这个
    #    专门用来防「注释说了代码没做的事」的测试，自己就是那样一处。
    dl_seeded = calls_manual_seed(recon_dl)
    denies = [n for n, t in docs.items()
              if re.search(r'never calls?\s+`?torch\.manual_seed|从未调用\s*`?torch\.manual_seed', t)]
    # 【覆盖范围有限，如实说明】这里匹配的是【目前文档里实际用过的】几种措辞，
    # 不是「任何声称已加入种子的说法」。换一种写法就可能漏——所以本测试只声称
    # 「覆盖已知措辞的双向检查」，不声称锁死了全部文档表述。
    affirms = [n for n, t in docs.items()
               if re.search(r'gained\s+`?torch\.manual_seed|加入\s*`?torch\.manual_seed'
                            r'|now takes `seed=0` and pins|RNG was pinned|pinned only after'
                            r'|RNG 是在.*才固定', t)]   # 不含 AST-detected：
    # 那是在介绍检查机制，不是在声称调用当前存在——把它算作肯定陈述，会让
    # 「将来合法删除 seed 并同步了所有事实文档」的情形反被这条断言判为违规。
    check(not (dl_seeded and denies),
          f"recon_dl 有 manual_seed 时无文档声称它没有（违规: {denies or '无'}）")
    # 只在断言真被触发时才列文件名：前件为假时列出来会让一条 PASS 看着像有问题。
    _bad = affirms if not dl_seeded else []
    check(not _bad, "recon_dl 无 manual_seed 时无文档声称已加入"
                    + (f"（违规: {_bad}）" if _bad else "（当前代码确有调用，此向不适用）"))

    # ①b 变异自检：把真实调用注释掉之后，AST 判定必须翻转为 False，而字符串搜索
    #     仍会报 True。没有这一条，「AST 比字符串搜索强」就只是注释里的一句声称。
    mutated = recon_dl.replace('    torch.manual_seed(seed)\n',
                               '    # torch.manual_seed(seed)\n')
    check(mutated != recon_dl and not calls_manual_seed(mutated)
          and 'torch.manual_seed' in mutated,
          "变异自检：注释掉调用后 AST 翻转为 False，而字符串搜索仍为 True")

    # ② 加种子后从未重跑比对过，因此不得出现「统计上等价」这类判断。
    #    否定用法也一并禁止——与其给检查器开例外，不如换一种说法。
    equiv = [n for n, t in docs.items()
             if 'statistically equivalent' in t or '统计上相当' in t]
    check(not equiv, f"无未经重跑支持的等价性措辞（违规: {equiv or '无'}）")

    # ③ seed-fixed 只能用于训练侧 RNG 确实固定、且产物也产自固定之后的那条线。
    #    研究四(seg3d_train)满足；研究三(recon_dl)的已提交产物早于补种子，不满足。
    check(calls_manual_seed(seg3d_train), "seg3d_train 确有 manual_seed 调用（研究四标 seed-fixed 才成立）")
    bad = [n for n in ('README.md', 'README.zh-CN.md')
           for ln in docs[n].split('\n')
           if 'recon_dl' in ln and ('seed-fixed' in ln or '种子固定' in ln)]
    check(not bad, f"能力表未把研究三标成 seed-fixed（违规 {len(bad)} 行）")

    # ④ packaging inventory、root 产品模块、实际 local imports 与公开架构清单同源核对。
    #    不锁 LOC：行数随正常维护频繁变化，不能让每加一行都迫使公开文档改动。
    pyproject = rd('pyproject.toml')
    module_block = re.search(r'py-modules\s*=\s*\[(.*?)\]', pyproject, re.S)
    declared = set(re.findall(r'"([a-z_0-9]+)"', module_block.group(1))) if module_block else set()
    actual = {os.path.splitext(name)[0] for name in os.listdir(_ROOT)
              if re.fullmatch(r'[a-z_0-9]+\.py', name)}

    local_imports = set()
    qt_importers = set()
    for module in actual:
        tree = ast.parse(rd(f'{module}.py'))
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots.add(node.module.split('.')[0])
        local_imports.update(roots & actual)
        if 'PySide6' in roots:
            qt_importers.add(module)

    # constants.py 无 Qt，但属于常量表，不计入“compute modules”。
    qt_free_compute = actual - qt_importers - {'constants'}
    arch = rd('docs/ARCHITECTURE.md')
    block = arch.split('—— Qt-free compute modules')[1]
    block = block.split('\n', 1)[1].split('——')[0]   # 跳过分隔行自身（它首尾都有 ——）
    listed = re.findall(r'^([a-z_0-9]+)\.py\s{2,}', block, re.M)
    listed = [m for m in listed if m != 'constants']          # 常量表不算计算模块
    check(len(listed) >= 5, f"模块清单解析出 {len(listed)} 条（<5 说明是本测试的定位写错了）")
    count_match = re.search(r'\b(\d+) Qt-free compute modules', arch)
    claimed = int(count_match.group(1)) if count_match else None

    def inventory_errors(declared_modules, listed_modules, claimed_count):
        errors = []
        if declared_modules != actual:
            errors.append(f"pyproject delta={sorted(declared_modules ^ actual)}")
        missing_imports = local_imports - declared_modules
        if missing_imports:
            errors.append(f"local imports absent from wheel={sorted(missing_imports)}")
        if set(listed_modules) != qt_free_compute:
            errors.append(f"ARCHITECTURE delta={sorted(set(listed_modules) ^ qt_free_compute)}")
        if claimed_count != len(qt_free_compute):
            errors.append(f"claimed={claimed_count}, actual Qt-free compute={len(qt_free_compute)}")
        return errors

    inventory_bad = inventory_errors(declared, listed, claimed)
    check(not inventory_bad,
          f"pyproject/root imports/ARCHITECTURE inventory 一致（问题: {inventory_bad or '无'}）")
    check(len(declared) == len(actual) and len(qt_free_compute) == claimed,
          f"当前 candidate inventory：{len(declared)} top-level modules / "
          f"{len(qt_free_compute)} Qt-free compute modules")

    # Package modules are a separate inventory, but remain part of wheel and docs.
    package_block = re.search(r'packages\s*=\s*\[(.*?)\]', pyproject, re.S)
    declared_packages = set(re.findall(r'"([a-z_0-9]+)"', package_block.group(1))) if package_block else set()
    ui_dir = os.path.join(_ROOT, 'workstation_ui')
    ui_modules = {name for name in os.listdir(ui_dir)
                  if re.fullmatch(r'[a-z_0-9]+\.py', name) and name != '__init__.py'}
    ui_listed = set(re.findall(r'^workstation_ui/([a-z_0-9]+\.py)\s{2,}', arch, re.M))
    def package_inventory_errors(packages, listed):
        errors = []
        if 'workstation_ui' not in packages:
            errors.append('wheel 未声明 workstation_ui 包')
        missing = ui_modules - listed
        extra = listed - ui_modules
        if missing:
            errors.append(f"文档缺少 workstation_ui 模块：{sorted(missing)}")
        if extra:
            errors.append(f"文档列出不存在的 workstation_ui 模块：{sorted(extra)}")
        return errors

    package_errors = package_inventory_errors(declared_packages, ui_listed)
    check(not package_errors and len(ui_modules) == 10,
          f"workstation_ui wheel/docs inventory 一致（源码 {sorted(ui_modules)}，"
          f"文档 {sorted(ui_listed)}；错误 {package_errors or '无'}）")
    check(any('project_save.py' in error for error in
              package_inventory_errors(declared_packages, ui_listed - {'project_save.py'})),
          "known-bad package inventory：移除 project_save 清单项会被拒绝")
    check(any('workstation_ui' in error for error in
              package_inventory_errors(declared_packages - {'workstation_ui'}, ui_listed)),
          "known-bad package inventory：移除 wheel 包声明会被拒绝")

    # known-bad 自检只改 synthetic set；不触碰 tracked pyproject/Markdown。
    mutated_errors = inventory_errors(declared - {'dicom_geometry'}, listed, claimed)
    check(any('dicom_geometry' in error for error in mutated_errors),
          "known-bad inventory：synthetic 移除 dicom_geometry 会被 checker 拒绝")


def main_run(argv=None):
    """Run this module without Qt and report assertion totals through one callback."""
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument('--include-history', action='store_true',
                        help='also run the README hash check requiring full Git history')
    args = parser.parse_args(argv)
    checks = []
    failures = []

    def check(condition, label):
        passed = bool(condition)
        checks.append(passed)
        print(('  PASS ' if passed else '  FAIL ') + label)
        if not passed:
            failures.append(label)

    test_public_wording_gate(check)
    test_markdown_emphasis_renders(check)
    test_ordering_claims_hold_on_recompute(check)
    test_dependency_declaration_complete(check)
    test_repository_contains_no_restricted_files(check)
    test_withdrawn_claims_stay_withdrawn(check)
    test_model_checksums(check)
    test_performance_artifact_contract(check)
    test_doc_code_consistency(check)
    if args.include_history:
        test_readme_self_attestation(check)
    total, passed = len(checks), sum(checks)
    print(f"\nCHECKS total={total} passed={passed} failed={total - passed}")
    print("全部通过" if not failures else f"{len(failures)} 项失败: " + "; ".join(failures))
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main_run())
