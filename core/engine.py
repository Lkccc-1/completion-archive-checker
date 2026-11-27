"""检查引擎：类型/单位过滤、匹配、整类缺失聚合、人工纠正。"""  # 单行 docstring：本文件的职责边界
from __future__ import annotations  # 延迟求值注解：类型提示只是字符串，运行时不求值

from collections import Counter, defaultdict  # Counter 计数 / defaultdict 自动建桶
from datetime import datetime  # 生成报告时间戳
from typing import Any, Callable  # Any 通用类型；Callable 本文件实际未用到（历史遗留）

from .matcher import Matcher, ProgressFn  # 真正的匹配器在 matcher.py；ProgressFn 是进度回调类型
from .models import (  # 数据模型与状态常量集中从 models 导入
    DOC_TYPES,  # 资料类型代码 → 中文名
    STATE_MATCHED,  # 已匹配
    STATE_MISSING,  # 缺失
    STATE_NA,  # 不适用
    STATE_SUSPECT,  # 疑似
    UNITS,  # 全部归档单位
    CategoryGap,  # 整类缺失的数据结构
    CheckReport,  # 最终报告
    Checkpoint,  # 单个检查点
    CheckpointSet,  # 检查点全集（含节点树）
    FileRecord,  # 扫描到的单个文件
    MatchResult,  # 单个检查点的匹配结果
)


def filter_checkpoints(  # 按资料类型 / 项目类型 / 单位筛出本次要检查的检查点
    checkpoints: list[Checkpoint],  # 全部检查点
    doc_type: str,  # 资料类型，如 "8"
    project_type: str,  # 项目类型，如 "82"
    unit: str,  # 归档单位；空字符串 = 不按单位筛
    include_retention: bool = False,  # 是否把「只管保期限、不归本单位归档」的也纳入
) -> list[Checkpoint]:  # 返回筛选后的列表
    out: list[Checkpoint] = []  # 结果收集器
    for cp in checkpoints:  # 逐个检查
        if doc_type and not cp.code.startswith(doc_type):  # 编码不以 "8" 开头 → 不是本资料类型
            continue  # 跳过
        if project_type and not cp.code.startswith(project_type):  # 编码不以 "82" 开头 → 不是本项目类型
            continue  # 跳过
        units = set(cp.filing_units)  # filing 字符串拆成单位列表并去重
        selected = not unit or unit in units or "相关" in units  # 没选单位 / 命中本单位 / 标了 "相关" → 选中
        if not selected and include_retention and cp.retention.get(unit):  # 兜底：保管期限表里给本单位留了期限
            selected = True  # 也纳入
        if selected:  # 最终选中
            out.append(cp)  # 加入结果
    return out  # 返回


def detect_project_types(  # 从文件编码里统计项目类型，按出现次数排序
    files: list[FileRecord], checkpoint_set: CheckpointSet, doc_type: str  # 文件 / 检查点全集 / 资料类型
) -> list[tuple[str, int]]:  # 返回 [(项目类型编码, 出现次数)]
    known = {  # 合法的项目类型集合
        node.code  # 二级节点的编码，如 "82"
        for node in checkpoint_set.nodes  # 遍历节点树
        if node.level == 2 and node.code.startswith(doc_type)  # 只取二级节点且属于本资料类型
    }
    counts: Counter[str] = Counter()  # 计数器：项目类型 → 次数
    for file in files:  # 遍历每个文件
        for code in file.codes:  # 文件可能有多个编码
            if len(code) >= 3 and code[:2] in known:  # 至少 3 位，且前两位是已知项目类型
                counts[code[:2]] += 1  # 该类型 +1
    return counts.most_common()  # 按次数从多到少返回


def resolve_project_type(  # 决定本次用哪个项目类型
    files: list[FileRecord], checkpoint_set: CheckpointSet, doc_type: str, project_type: str  # 入参同 detect
) -> tuple[str, list[tuple[str, int]]]:  # 返回 (最终类型, 检测明细)
    detected = detect_project_types(files, checkpoint_set, doc_type)  # 先自动检测
    if project_type and project_type != "auto":  # 用户明确指定了类型
        return project_type, detected  # 用户说了算；检测结果只做参考
    if detected:  # 自动模式且有检测结果
        return detected[0][0], detected  # 取出现次数最多的
    raise ValueError(  # 既没指定、也检测不出来 → 停下来
        "未能从文件夹编码自动识别项目类型（如 8232 这类 3~4 位编码）。"  # 给用户看的中文提示
        "请手动选择项目类型，或确认资料目录中是否保留了分类号。"
    )


def apply_overrides(results: list[MatchResult], overrides: dict[str, dict[str, Any]]) -> None:  # 把人工纠正应用到匹配结果上（原地修改）
    state_map = {  # 历史/界面上的叫法 → 内部状态常量
        "已匹配": STATE_MATCHED,  # 正常匹配
        "缺失": STATE_MISSING,  # 确认缺
        "不适用": STATE_NA,  # 不适用
        "疑似": STATE_SUSPECT,  # 疑似
        "已提供": STATE_MATCHED,  # 旧叫法
        "已提供（改判已匹配）": STATE_MATCHED,  # 旧叫法
        "确认缺失": STATE_MISSING,  # 旧叫法
    }
    for result in results:  # 遍历每条结果
        override = overrides.get(result.checkpoint.id)  # 按检查点 id 找人工纠正记录
        if not override:  # 没有纠正
            continue  # 跳过
        state = state_map.get(str(override.get("state") or ""))  # 把界面文字翻成状态常量；未知则 None
        if state:  # 认识这个状态
            result.state = state  # 覆盖自动判定
        result.note = str(override.get("note") or "")  # 人工备注
        result.manual = True  # 打上「人工改过」标记
        if result.note:  # 有备注
            result.reason = f"人工纠正：{result.note}"  # 原因里带上备注
        elif state:  # 没备注但有状态
            result.reason = f"人工纠正为“{state}”"  # 只写改成了什么


def build_category_gaps(results: list[MatchResult]) -> list[CategoryGap]:  # 把「成批全缺」聚合成整类缺失
    all_groups: dict[str, list[MatchResult]] = defaultdict(list)  # 第一级分组：code 前 3 位 → 结果列表
    for result in results:  # 遍历所有结果
        code = result.checkpoint.code  # 检查点编码，如 "8232"
        prefix = code[:3] if len(code) >= 3 else code  # 取前 3 位作为类别前缀，如 "823"
        all_groups[prefix].append(result)  # 放进对应桶

    covered_prefixes: set[str] = set()  # 已被第一级报过的前缀，防止第二级重复
    gaps: list[CategoryGap] = []  # 结果列表

    for prefix, items in all_groups.items():  # 第一级：按类别前缀
        if len(items) >= 3 and all(item.state == STATE_MISSING for item in items):  # 至少 3 条且全部缺失
            first = items[0].checkpoint  # 拿第一条做代表
            gaps.append(  # 报一条整类缺失
                CategoryGap(
                    code=prefix,  # 类别编码 "823"
                    category=_category_name(results, prefix, first),  # 类别中文名
                    path=first.path,  # 类别路径
                    count=len(items),  # 缺了多少条
                )
            )
            covered_prefixes.add(prefix)  # 标记已覆盖

    leaf_groups: dict[str, list[MatchResult]] = defaultdict(list)  # 第二级分组：叶子节点 → 结果列表
    for result in results:  # 再遍历一次
        code = result.checkpoint.code  # 编码
        prefix = code[:3] if len(code) >= 3 else code  # 同样的类别前缀
        if prefix in covered_prefixes:  # 第一级已经报过
            continue  # 跳过，避免重复
        leaf_groups[result.checkpoint.node_key].append(result)  # 按叶子节点归组

    for items in leaf_groups.values():  # 第二级：按叶子
        if len(items) < 2 or not all(item.state == STATE_MISSING for item in items):  # 少于 2 条，或有一条不缺失
            continue  # 不报
        first = items[0].checkpoint  # 代表
        gaps.append(  # 报叶子级缺失
            CategoryGap(
                code=first.code,  # 用叶子代表的编码
                category=first.category,  # 叶子类别名
                path=first.path,  # 路径
                count=len(items),  # 数量
            )
        )

    return sorted(gaps, key=lambda item: (item.code, -item.count))  # 先按编码升序，再按缺失数降序


def _group_name(cp: Checkpoint, prefix: str) -> str:  # 取分组的中文名
    if cp.code == prefix:  # 检查点编码正好等于前缀
        return cp.category  # 直接用它的类别名
    if len(cp.path) >= 2:  # 路径至少两级
        return cp.path[-2]  # 用上一级名字（类别名）
    return cp.category  # 兜底


def _category_name(results: list[MatchResult], prefix: str, fallback: Checkpoint) -> str:  # 兼容旧签名的包装
    return _group_name(fallback, prefix)  # results 没用到，只是为了不改调用方


def build_stats(results: list[MatchResult]) -> dict[str, Any]:  # 汇总总数 / 各状态数量 / 完整率 / 分类别明细
    counter = Counter(result.state for result in results)  # 一次遍历数出各状态数量
    total = len(results)  # 总数
    na = counter[STATE_NA]  # 不适用的数量
    denominator = max(1, total - na)  # 分母剔除 NA；max 防 0
    by_category: dict[str, dict[str, Any]] = {}  # 分类别统计
    for result in results:  # 遍历每条结果
        cp = result.checkpoint  # 检查点
        prefix = cp.code[:3] if len(cp.code) >= 3 else cp.code  # 类别前缀
        item = by_category.setdefault(  # 没有就建一个全 0 的桶
            prefix,
            {
                "code": prefix,
                "category": _group_name(cp, prefix),
                "total": 0,
                "matched": 0,
                "suspect": 0,
                "missing": 0,
                "na": 0,
            },
        )
        item["total"] += 1  # 该类别总数 +1
        if result.state == STATE_MATCHED:  # 已匹配
            item["matched"] += 1
        elif result.state == STATE_SUSPECT:  # 疑似
            item["suspect"] += 1
        elif result.state == STATE_MISSING:  # 缺失
            item["missing"] += 1
        else:  # 剩下的都算不适用
            item["na"] += 1

    categories = []  # 输出列表
    for item in by_category.values():  # 每个类别
        denom = max(1, item["total"] - item["na"])  # 同样剔除 NA
        item["completeness"] = item["matched"] / denom  # 类别完整率
        categories.append(item)  # 收集
    categories.sort(key=lambda item: item["code"])  # 按编码排序，输出稳定

    return {  # 总统计
        "total": total,  # 检查点总数
        "matched": counter[STATE_MATCHED],  # 已匹配数
        "suspect": counter[STATE_SUSPECT],  # 疑似数
        "missing": counter[STATE_MISSING],  # 缺失数
        "na": counter[STATE_NA],  # 不适用数
        "manual": sum(1 for result in results if result.manual),  # 人工纠正过多少条
        "completeness": counter[STATE_MATCHED] / denominator,  # 总完整率
        "by_category": categories,  # 分类别明细
    }


def build_orphans(files: list[FileRecord], threshold: float) -> list[dict[str, Any]]:  # 挑出「分数太低、没归上类」的文件
    rows = []  # 结果
    for file in files:  # 遍历文件
        if file.best_score >= threshold:  # 最高分达到阈值 → 不算未归类
            continue
        rows.append(  # 记一行
            {
                "rel_path": file.rel_path,  # 相对路径
                "ext": file.ext,  # 扩展名
                "size": file.size,  # 大小
                "best_score": file.best_score,  # 最高匹配分
                "best_cp_id": file.best_cp_id,  # 最像的检查点 id
                "best_cp_text": file.best_cp_text,  # 最像的检查点文字
                "note": "",  # 备注留空
            }
        )
    rows.sort(key=lambda item: item["rel_path"])  # 按路径排序
    return rows


def add_inventory_surplus(  # 清单模式：补充「目录里有、清单里没有」的文件
    orphans: list[dict[str, Any]],  # 已有的未归类列表
    files: list[FileRecord],  # 全部文件
    results: list[MatchResult],  # 匹配结果
    doc_type: str,  # 资料类型
    project_type: str,  # 项目类型
) -> list[dict[str, Any]]:  # 返回合并后的列表
    """文件清单标准下，列出“目录里有、清单里没有”的文件。

    普通标准的未归类只按分数阈值挑（低于 0.40）；清单是逐份列举的，
    多出来的文件常常长得像清单里的某一份（0.5~0.6 分），按分数挑不出来。
    这里改成“没有被任何检查点当作证据用过”即算清单外，但只看本次
    资料类型 / 项目类型范围内的编码，免得把 9x 那部分误报。

    加了两道闸：证据每条只留前三份（同类文件名极像时，排第四的会被挤出去、
    它其实对得上清单），所以“最高分已到匹配阈值”的文件不算清单外；
    被挤出去的文件本来就对得上，只是没被展示。
    """  # docstring 结束
    used = {  # 已经被当作证据用过的文件路径
        item.rel_path
        for result in results
        if result.state != STATE_MISSING
        for item in result.evidence
    }
    seen = {item["rel_path"] for item in orphans}  # 已经在未归类列表里的，别重复
    extra: list[dict[str, Any]] = []  # 新发现的清单外文件
    for file in files:  # 遍历全部文件
        if file.rel_path in used or file.rel_path in seen:  # 已用过 / 已列出
            continue  # 跳过
        if file.best_score >= Matcher.MATCH_THRESHOLD:  # 高分文件可能是被前 3 名挤掉的，不算清单外
            continue  # 跳过
        in_scope = any(  # 是否落在本次资料类型 + 项目类型范围内
            code.startswith(doc_type) and code.startswith(project_type)
            for code in file.codes
        )
        if not in_scope:  # 不在范围内
            continue  # 跳过，免得误报 9x 那部分
        extra.append(  # 记一行清单外文件
            {
                "rel_path": file.rel_path,  # 相对路径
                "ext": file.ext,  # 扩展名
                "size": file.size,  # 大小
                "best_score": file.best_score,  # 最高匹配分
                "best_cp_id": file.best_cp_id,  # 最像的检查点 id
                "best_cp_text": file.best_cp_text,  # 最像的检查点文字
                "note": "清单里没有：目录里有这份文件，但没有被任何检查点用上",  # 明确原因
            }
        )
    rows = orphans + extra  # 合并
    rows.sort(key=lambda item: item["rel_path"])  # 统一按路径排序
    return rows


def content_available() -> tuple[bool, str]:  # 检查读正文/查印章的可选依赖是否装齐
    """读正文/查印章的依赖是否就绪（pymupdf + opencv + numpy）。"""  # 单行 docstring
    try:  # 逐个试导入
        import numpy  # noqa: F401  # 数值计算
        import cv2  # noqa: F401  # OpenCV，查印章
        import pymupdf  # noqa: F401  # 读 PDF
    except Exception as exc:  # noqa: BLE001  # 任何一个缺失
        return False, f"缺少读 PDF 的依赖：{exc}"  # 返回失败原因
    return True, ""  # 全齐


def check(  # 检查主流程：编排过滤、匹配、可选正文补证、人工纠正、汇总
    checkpoint_set: CheckpointSet,  # 检查点全集
    files: list[FileRecord],  # 扫描到的文件
    doc_type: str,  # 资料类型
    project_type: str,  # 项目类型（可为 "auto"）
    unit: str,  # 归档单位
    *,  # 以下是仅关键字参数
    include_retention: bool = False,  # 是否纳入只管保期限的检查点
    overrides: dict[str, dict[str, Any]] | None = None,  # 人工纠正
    project_name: str = "",  # 项目名（展示用）
    root: str = "",  # 资料根目录（正文补证需要）
    progress: ProgressFn | None = None,  # 匹配进度回调
    content: dict[str, Any] | None = None,  # 正文补证选项
    content_progress: ProgressFn | None = None,  # 正文补证进度回调
) -> CheckReport:  # 返回完整报告
    resolved_type, detected = resolve_project_type(files, checkpoint_set, doc_type, project_type)  # 先定项目类型
    filtered = filter_checkpoints(  # 再筛检查点
        checkpoint_set.checkpoints, doc_type, resolved_type, unit, include_retention
    )
    if not filtered:  # 筛完一条不剩
        raise ValueError(  # 报错，提示调整条件
            f"当前筛选条件下没有检查点：资料类型 {DOC_TYPES.get(doc_type, doc_type)}、"
            f"项目类型 {resolved_type}、单位 {unit}。请调整筛选条件。"
        )

    matcher = Matcher(  # 建匹配器
        filtered,  # 只匹配筛出来的检查点
        project_name=project_name,  # 项目名
        known_codes=[cp.code for cp in checkpoint_set.checkpoints],  # 全部检查点编码，用于识别文件编码
    )
    results = matcher.match(files, progress=progress)  # 跑匹配（耗时主战场）

    content_stats: dict[str, Any] = {"enabled": False}  # 正文补证统计默认关闭
    options = content or {}  # 没传选项就空字典
    if options.get("enabled") and root:  # 开关打开且有根目录
        try:  # 正文补证是可选能力，失败不能拖垮整次检查
            from .content import enrich_with_content  # 延迟导入：不启用就不加载重依赖
            from .pdf_reader import ContentReader  # 同上

            reader = ContentReader(  # 建正文读取器
                use_ocr=bool(options.get("use_ocr", True)),  # 是否 OCR
                max_pages=int(options.get("max_pages", 3)),  # 每份最多读几页
                check_seal=bool(options.get("check_seal", True)),  # 是否查印章
                cache_path=options.get("cache_path"),  # 缓存位置
            )
            stats_obj = enrich_with_content(  # 用正文/印章补证据
                results,
                files,
                root,
                reader,
                max_files=int(options.get("max_files", 80)),  # 最多处理多少份
                check_seal=bool(options.get("check_seal", True)),  # 再传一次（下游用）
                deep=bool(options.get("deep", False)),  # 是否深读
                deep_max_files=int(options.get("deep_max_files", 40)),  # 深读上限
                respect_ids=set(overrides or {}),  # 人工纠正过的不碰
                progress=content_progress,  # 进度回调
            )
            reader.save()  # 保存缓存
            content_stats = {"enabled": True, **stats_obj.to_dict()}  # 合并统计
        except Exception as exc:  # noqa: BLE001  # 任何异常
            content_stats = {"enabled": False, "error": f"{type(exc).__name__}: {exc}"}  # 只记录，不抛出

    if overrides:  # 有人工纠正
        apply_overrides(results, overrides)  # 覆盖自动判定

    gaps = build_category_gaps(results)  # 整类缺失（基于最终状态）
    stats = build_stats(results)  # 统计（基于最终状态）
    orphans = build_orphans(files, matcher.SUSPECT_THRESHOLD)  # 未归类文件
    used = {  # 已被当作证据用过的文件
        item.rel_path
        for result in results
        if result.state != STATE_MISSING
        for item in result.evidence
    }
    orphans = [item for item in orphans if item["rel_path"] not in used]  # 正文救回的不算未归类
    if checkpoint_set.meta.get("mode") == "inventory":  # 清单模式
        orphans = add_inventory_surplus(  # 补充「目录有、清单没有」
            orphans, files, results, doc_type, resolved_type
        )

    type_name = resolved_type  # 项目类型中文名的默认值
    for node in checkpoint_set.project_types(doc_type):  # 遍历该项目类型下的二级节点
        if node.code == resolved_type:  # 找到对应编码
            type_name = f"{node.code} {node.name}"  # 拼成 "82 交流输电线路"
            break  # 找到就停

    meta: dict[str, Any] = {  # 报告元信息
        "project_name": project_name or root,  # 没给项目名就用根目录
        "root": root,  # 资料根目录
        "doc_type": doc_type,  # 资料类型代码
        "doc_type_name": DOC_TYPES.get(doc_type, doc_type),  # 资料类型中文名
        "project_type": resolved_type,  # 项目类型代码
        "project_type_name": type_name,  # 项目类型中文名
        "unit": unit,  # 归档单位
        "include_retention": include_retention,  # 是否纳入了保管期限兜底
        "template_name": checkpoint_set.meta.get("template_name", ""),  # 模板名
        "template_hash": checkpoint_set.meta.get("source_hash", ""),  # 模板哈希（判断模板是否变过）
        "template_schema": checkpoint_set.meta.get("schema_version", 2),  # 模板格式版本
        "generated_at": datetime.now().isoformat(timespec="seconds"),  # 生成时间，精确到秒
        "filtered_total": len(filtered),  # 本次筛出多少检查点
        "related_count": sum(1 for cp in filtered if "相关" in cp.filing_units),  # 其中 "相关" 类多少
        "detected_types": [{"code": code, "count": count} for code, count in detected],  # 自动识别明细
        "match_threshold": matcher.MATCH_THRESHOLD,  # 匹配阈值快照
        "suspect_threshold": matcher.SUSPECT_THRESHOLD,  # 疑似阈值快照
        "units": list(UNITS),  # 全部单位
        "content": content_stats,  # 正文补证结果
    }

    return CheckReport(meta=meta, results=results, category_gaps=gaps,  # 组装报告
                       orphan_files=orphans, stats=stats)  # 未归类文件 + 统计


def reapply_overrides(  # 人工纠正变了，但不重跑匹配，只重算派生数据
    report: CheckReport, overrides: dict[str, dict[str, Any]]
) -> CheckReport:  # 返回新报告
    """人工纠正后不重跑匹配，只重算状态、整类缺失和统计。"""  # 单行 docstring
    for result in report.results:  # 遍历每条结果
        result.manual = False  # 清掉人工标记
        result.note = ""  # 清掉人工备注
        if result.auto_state:  # 有自动判定快照
            result.state = result.auto_state  # 还原状态
            result.reason = result.auto_reason  # 还原原因
    apply_overrides(report.results, overrides)  # 再套用当前纠正
    return CheckReport(  # 重建报告；匹配结果和未归类列表原样复用
        meta=report.meta,  # 元信息不变
        results=report.results,  # 结果对象复用
        category_gaps=build_category_gaps(report.results),  # 重算整类缺失
        orphan_files=report.orphan_files,  # 未归类列表不变
        stats=build_stats(report.results),  # 重算统计
    )
