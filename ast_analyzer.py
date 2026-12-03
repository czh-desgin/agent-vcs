import argparse
import ast
import json
import sys
from pathlib import Path
from typing import Any

CONTAINER_NODES: tuple[type[ast.AST], ...] = (
    ast.If,
    ast.With,
    ast.AsyncWith,
    ast.Try,
)
if hasattr(ast, "TryStar"):  # Python 3.11+ 的 except*
    CONTAINER_NODES = (*CONTAINER_NODES, ast.TryStar)


def _format_func_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """将函数/方法节点格式化为规范签名（含装饰器、参数、默认值与返回值标注）"""
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_str = ast.unparse(node.args)
    ret_str = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    sig = f"{prefix} {node.name}({args_str}){ret_str}"

    if node.decorator_list:
        decs = " ".join(f"@{ast.unparse(d)}" for d in node.decorator_list)
        return f"{decs} {sig}"
    return sig


def _format_class_signature(node: ast.ClassDef) -> str:
    """将类定义格式化为规范字符串（含装饰器与继承列表）"""
    bases = [ast.unparse(b) for b in node.bases]
    for kw in node.keywords:
        if kw.arg is None:
            bases.append(f"**{ast.unparse(kw.value)}")
        else:
            bases.append(f"{kw.arg}={ast.unparse(kw.value)}")

    base_part = f"({', '.join(bases)})" if bases else ""
    sig = f"class {node.name}{base_part}"

    if node.decorator_list:
        decs = " ".join(f"@{ast.unparse(d)}" for d in node.decorator_list)
        return f"{decs} {sig}"
    return sig


def _record_signature(signatures: dict[str, str], name: str, sig: str) -> None:
    """记录签名；遇到同名定义（如 @property/@setter、条件分支定义）时拼接保留"""
    if name in signatures:
        signatures[name] = f"{signatures[name]} | {sig}"
    else:
        signatures[name] = sig


def _collect_body(
    body: list[ast.stmt],
    prefix: str,
    signatures: dict[str, str],
) -> None:
    """提取当前作用域的函数与类（下钻条件/异常/上下文容器，但绝不进入函数体）"""
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            full_name = f"{prefix}{node.name}"
            _record_signature(signatures, full_name, _format_func_signature(node))
        elif isinstance(node, ast.ClassDef):
            full_name = f"{prefix}{node.name}"
            _record_signature(signatures, full_name, _format_class_signature(node))
            _collect_body(node.body, f"{full_name}.", signatures)
        elif isinstance(node, CONTAINER_NODES):
            _collect_body(node.body, prefix, signatures)
            for attr in ("orelse", "finalbody"):
                sub = getattr(node, attr, None)
                if sub:
                    _collect_body(sub, prefix, signatures)
            for handler in getattr(node, "handlers", []):
                _collect_body(handler.body, prefix, signatures)
        elif hasattr(ast, "Match") and isinstance(node, ast.Match):
            for case in node.cases:
                _collect_body(case.body, prefix, signatures)


def extract_signatures(source: str, filename: str = "<string>") -> dict[str, str]:
    """解析 Python 源码并提取所有顶层与类级接口签名"""
    tree = ast.parse(source, filename=filename)
    signatures: dict[str, str] = {}
    _collect_body(tree.body, "", signatures)
    return signatures


def diff_sources(
    old_source: str,
    new_source: str,
    file_path: str = "<string>",
) -> dict[str, Any]:
    """比对两版 Python 源码的接口签名差异；遇到语法或解析错误时安全返回错误信息"""
    try:
        old_sigs = extract_signatures(old_source, filename=f"{file_path}(old)")
        new_sigs = extract_signatures(new_source, filename=f"{file_path}(new)")
    except (SyntaxError, ValueError, RecursionError) as e:
        lineno = getattr(e, "lineno", None)
        msg = getattr(e, "msg", None) or str(e)
        loc = f"（第 {lineno} 行）" if lineno is not None else ""
        return {
            "file": file_path,
            "has_changes": False,
            "added": [],
            "removed": [],
            "modified": [],
            "error": f"语法解析失败{loc}：{msg}",
        }

    old_keys = set(old_sigs)
    new_keys = set(new_sigs)

    added = [
        {"symbol": k, "signature": new_sigs[k]}
        for k in sorted(new_keys - old_keys)
    ]
    removed = [
        {"symbol": k, "signature": old_sigs[k]}
        for k in sorted(old_keys - new_keys)
    ]
    modified = [
        {"symbol": k, "old": old_sigs[k], "new": new_sigs[k]}
        for k in sorted(old_keys & new_keys)
        if old_sigs[k] != new_sigs[k]
    ]

    return {
        "file": file_path,
        "has_changes": bool(added or removed or modified),
        "added": added,
        "removed": removed,
        "modified": modified,
        "error": None,
    }


def format_diff_report(diff: dict[str, Any]) -> str:
    """将差异结果格式化为易读摘要（供终端打印及后续写入 Agent 信箱）"""
    file_label = diff.get("file") or "<string>"
    if diff.get("error"):
        return f"[跳过] {file_label}: {diff['error']}"

    if not diff.get("has_changes"):
        return f"[无接口变动] {file_label} 仅修改了内部实现或注释，对外签名未变。"

    lines = [f"[接口变动] {file_label} 检测到以下签名变化："]
    for item in diff["added"]:
        lines.append(f"  + 新增 {item['symbol']}: {item['signature']}")
    for item in diff["removed"]:
        lines.append(f"  - 删除 {item['symbol']}: {item['signature']}")
    for item in diff["modified"]:
        lines.append(f"  ~ 修改 {item['symbol']}:")
        lines.append(f"      旧: {item['old']}")
        lines.append(f"      新: {item['new']}")
    return "\n".join(lines)


def _read_text(path: Path) -> str:
    """按 utf-8-sig -> utf-8 -> gb18030 依次尝试解码，兼容 BOM 与中文 GBK 源码"""
    raw = path.read_bytes()
    last_err: UnicodeDecodeError | None = None
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError as e:
            last_err = e
    raise ValueError(f"无法解码文件 {path}（已尝试 UTF-8 / GB18030）：{last_err}") from last_err


def _display_path(path: Path) -> str:
    """优先返回相对当前工作目录的路径，跨目录或跨盘符时回退为绝对路径"""
    resolved = path.resolve()
    try:
        return resolved.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return str(resolved)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent-VCS Python AST 接口签名分析器")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inspect = sub.add_parser("inspect", help="提取单个 Python 文件的接口签名")
    p_inspect.add_argument("file", help="Python 文件路径")
    p_inspect.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_diff = sub.add_parser("diff", help="比对两个 Python 文件的接口签名差异")
    p_diff.add_argument("old_file", help="旧版本文件路径")
    p_diff.add_argument("new_file", help="新版本文件路径")
    p_diff.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        if args.cmd == "inspect":
            path = Path(args.file)
            sigs = extract_signatures(_read_text(path), filename=str(path))
            if args.json:
                print(json.dumps(sigs, ensure_ascii=False, indent=2))
            else:
                print(f"[接口清单] {_display_path(path)}（共 {len(sigs)} 项）：")
                for name, sig in sigs.items():
                    print(f"  - {name}: {sig}")
            return 0

        old_path = Path(args.old_file)
        new_path = Path(args.new_file)
        diff = diff_sources(
            _read_text(old_path),
            _read_text(new_path),
            file_path=_display_path(new_path),
        )
        if args.json:
            print(json.dumps(diff, ensure_ascii=False, indent=2))
        else:
            print(format_diff_report(diff))
        return 1 if diff.get("error") else 0
    except (OSError, SyntaxError, ValueError, RecursionError, UnicodeDecodeError) as e:
        print(f"[错误] {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())