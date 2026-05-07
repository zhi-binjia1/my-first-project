#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
代码审查与重构 Agent
--------------------------------
功能：
1. 获取 Git diff
2. 调用 OpenAI 模型审查代码
3. 输出结构化问题列表
4. 为高风险文件生成 unified diff patch 建议
5. 生成 Markdown/JSON 报告

用法：
  export OPENAI_API_KEY="你的key"
  python code_review_agent.py --base origin/main
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
from datetime import datetime
from textwrap import dedent
from typing import Any, Dict, List, Optional

from openai import OpenAI


IGNORE_DIRS = {
    ".git",
    "node_modules",
    "dist",
    "build",
    "target",
    ".venv",
    "__pycache__",
    ".idea",
    ".vscode",
}

TEXT_HINT_EXTS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rb", ".php", ".cs",
    ".cpp", ".c", ".h", ".hpp", ".rs", ".swift", ".kt", ".kts", ".scala",
    ".sql", ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".env", ".sh", ".bat", ".ps1", ".xml", ".html", ".css", ".scss", ".less",
}

MAX_FILE_CHARS = 14000
MAX_DIFF_CHARS = 18000
MAX_CONTEXT_CHARS = 5000
DEFAULT_MODEL = "gpt-4o-mini"


def run_cmd(cmd: List[str], cwd: Optional[pathlib.Path] = None) -> str:
    result = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Command failed: {' '.join(cmd)}\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    return result.stdout.strip()


def git_root() -> pathlib.Path:
    out = run_cmd(["git", "rev-parse", "--show-toplevel"])
    return pathlib.Path(out).resolve()


def get_changed_files(base_ref: str) -> List[str]:
    out = run_cmd(
        ["git", "diff", "--name-only", "--diff-filter=ACMRTUXB", f"{base_ref}...HEAD"]
    )
    files = [line.strip() for line in out.splitlines() if line.strip()]
    return files


def is_ignored_path(rel_path: str) -> bool:
    parts = pathlib.PurePosixPath(rel_path).parts
    return any(part in IGNORE_DIRS for part in parts)


def truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = text[: limit // 2]
    tail = text[-limit // 2 :]
    return head + "\n\n...[TRUNCATED]...\n\n" + tail


def read_text_file(path: pathlib.Path, limit: int = MAX_FILE_CHARS) -> Optional[str]:
    try:
        with path.open("rb") as f:
            raw = f.read(limit + 1)
    except Exception:
        return None

    # 粗略判断二进制文件
    if b"\x00" in raw[:2048]:
        return None

    text = raw.decode("utf-8", errors="replace")
    if len(text) > limit:
        text = text[:limit] + "\n\n...[TRUNCATED]..."
    return text


def get_git_diff_for_file(base_ref: str, rel_path: str) -> str:
    try:
        diff = run_cmd(["git", "diff", "--unified=3", f"{base_ref}...HEAD", "--", rel_path])
        return truncate_text(diff, MAX_DIFF_CHARS)
    except Exception:
        return ""


def collect_repo_context(repo_root: pathlib.Path) -> str:
    candidates = [
        "README.md",
        "README",
        "package.json",
        "pyproject.toml",
        "requirements.txt",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "Cargo.toml",
    ]
    chunks: List[str] = []

    for name in candidates:
        p = repo_root / name
        if p.exists() and p.is_file():
            txt = read_text_file(p, limit=3000)
            if txt:
                chunks.append(f"### {name}\n{txt}")

    if not chunks:
        return "(无额外仓库上下文)"
    return truncate_text("\n\n".join(chunks), MAX_CONTEXT_CHARS)


def extract_json(text: str) -> Any:
    text = text.strip()

    # 去掉可能的 code fence
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)

    # 先直接解析
    try:
        return json.loads(text)
    except Exception:
        pass

    # 再尝试截取第一个大括号到最后一个大括号
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidate = text[start : end + 1]
        return json.loads(candidate)

    raise ValueError("模型输出无法解析为 JSON")


def call_llm_json(
    client: OpenAI,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> Dict[str, Any]:
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.2,
        response_format={"type": "json_object"},
    )
    content = resp.choices[0].message.content or "{}"
    return extract_json(content)


def call_llm_text(
    client: OpenAI,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> str:
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.1,
    )
    return (resp.choices[0].message.content or "").strip()


def review_single_file(
    client: OpenAI,
    model: str,
    repo_context: str,
    rel_path: str,
    diff_text: str,
    file_text: str,
) -> Dict[str, Any]:
    system_prompt = dedent(
        """
        你是资深代码审查员和重构工程师。
        你的目标是识别真实、可执行、对业务有影响的问题。
        重点关注：
        1) 逻辑 bug / 边界条件
        2) 安全问题
        3) 性能问题
        4) 可维护性问题
        5) 测试缺失
        6) 重构机会

        输出必须是严格 JSON，不要输出 markdown，不要输出额外解释。
        如果没有问题，findings 为空数组。
        """
    ).strip()

    user_prompt = dedent(
        f"""
        仓库上下文（可能包括 README / 配置）：
        {repo_context}

        当前审查文件：
        {rel_path}

        Git diff：
        {diff_text or "(该文件无 diff 或 diff 过长被截断)"}

        当前文件内容：
        {file_text or "(无法读取或为空)"}

        请输出 JSON，格式如下：
        {{
          "file": "{rel_path}",
          "overall": "一句话总体评价",
          "findings": [
            {{
              "severity": "critical|high|medium|low",
              "category": "bug|security|performance|maintainability|test|style",
              "line": 123,
              "title": "问题标题",
              "explanation": "为什么这是问题",
              "fix": "具体修复建议",
              "refactor_hint": "可选，重构方向"
            }}
          ]
        }}

        要求：
        - 只基于可见信息，不要臆测不存在的上下文
        - line 不确定时填 null
        - findings 只保留真正重要的问题，不要为了凑数
        """
    ).strip()

    data = call_llm_json(client, model, system_prompt, user_prompt)
    if "file" not in data:
        data["file"] = rel_path
    if "overall" not in data:
        data["overall"] = "未返回总体评价"
    if "findings" not in data or not isinstance(data["findings"], list):
        data["findings"] = []
    return data


def generate_patch_for_file(
    client: OpenAI,
    model: str,
    rel_path: str,
    file_text: str,
    findings: List[Dict[str, Any]],
) -> str:
    if not findings:
        return ""

    high_value_findings = [
        f for f in findings
        if str(f.get("severity", "")).lower() in {"critical", "high", "medium"}
    ]
    if not high_value_findings:
        return ""

    system_prompt = dedent(
        """
        你是代码修复器。
        目标：根据审查结果，对单个文件进行最小、稳妥、可直接应用的重构/修复。
        只输出 unified diff patch，不要解释，不要 markdown，不要代码块。
        如果无法安全修改，输出空字符串。
        """
    ).strip()

    user_prompt = dedent(
        f"""
        文件路径：
        {rel_path}

        当前文件内容：
        {file_text}

        审查发现：
        {json.dumps(high_value_findings, ensure_ascii=False, indent=2)}

        要求：
        1) 只修改这个文件
        2) 尽量最小改动
        3) patch 必须是标准 unified diff 格式
        4) 不要输出任何额外文字
        """
    ).strip()

    patch = call_llm_text(client, model, system_prompt, user_prompt)
    patch = patch.strip()

    if patch.startswith("```"):
        patch = re.sub(r"^```(?:diff|patch)?\s*", "", patch, flags=re.IGNORECASE)
        patch = re.sub(r"\s*```$", "", patch)

    return patch.strip()


def severity_rank(sev: str) -> int:
    mapping = {"critical": 4, "high": 3, "medium": 2, "low": 1}
    return mapping.get(str(sev).lower(), 0)


def build_markdown_report(
    repo_root: pathlib.Path,
    base_ref: str,
    results: List[Dict[str, Any]],
    patch_text: str,
) -> str:
    total_findings = sum(len(r.get("findings", [])) for r in results)
    severity_count = {"critical": 0, "high": 0, "medium": 0, "low": 0}

    for r in results:
        for f in r.get("findings", []):
            sev = str(f.get("severity", "low")).lower()
            if sev in severity_count:
                severity_count[sev] += 1

    lines: List[str] = []
    lines.append("# 代码审查与重构报告")
    lines.append("")
    lines.append(f"- 仓库：`{repo_root}`")
    lines.append(f"- 基线：`{base_ref}`")
    lines.append(f"- 生成时间：`{datetime.now().isoformat(timespec='seconds')}`")
    lines.append(f"- 审查文件数：`{len(results)}`")
    lines.append(f"- 问题总数：`{total_findings}`")
    lines.append(
        f"- 严重度统计：critical={severity_count['critical']}, high={severity_count['high']}, "
        f"medium={severity_count['medium']}, low={severity_count['low']}"
    )

    lines.append("")
    lines.append("## 总览")
    if total_findings == 0:
        lines.append("本次未发现明显高风险问题。")
    else:
        lines.append("本次发现若干值得优先处理的问题，请优先看 critical / high 项。")

    lines.append("")
    lines.append("## 文件级结果")

    for item in results:
        path = item.get("file", "unknown")
        overall = item.get("overall", "")
        findings = item.get("findings", [])

        lines.append(f"### `{path}`")
        lines.append(f"- 总体评价：{overall}")

        if not findings:
            lines.append("- 结论：未发现明显问题")
            lines.append("")
            continue

        for idx, f in enumerate(findings, 1):
            sev = str(f.get("severity", "low"))
            cat = str(f.get("category", "other"))
            line_no = f.get("line", None)
            title = f.get("title", "")
            explanation = f.get("explanation", "")
            fix = f.get("fix", "")
            refactor_hint = f.get("refactor_hint", "")

            lines.append(f"- **{idx}. [{sev.upper()} / {cat}] {title}**")
            if line_no is not None:
                lines.append(f"  - 行号：`{line_no}`")
            lines.append(f"  - 说明：{explanation}")
            lines.append(f"  - 建议：{fix}")
            if refactor_hint:
                lines.append(f"  - 重构提示：{refactor_hint}")

        lines.append("")

    lines.append("## 重构 Patch（建议稿）")
    if patch_text.strip():
        lines.append("```diff")
        lines.append(patch_text.strip())
        lines.append("```")
    else:
        lines.append("本次未生成 patch。")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="代码审查与重构 Agent")
    parser.add_argument("--base", default="origin/main", help="Git 基线，如 origin/main 或 main")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="OpenAI 模型名")
    parser.add_argument("--max-files", type=int, default=20, help="最多审查多少个文件")
    parser.add_argument("--out", default="reports/code_review_report.md", help="Markdown 报告输出路径")
    parser.add_argument("--json-out", default="reports/code_review_report.json", help="JSON 报告输出路径")
    parser.add_argument("--patch-out", default="reports/suggested_refactors.patch", help="patch 输出路径")
    parser.add_argument("--no-patch", action="store_true", help="不生成 patch")
    args = parser.parse_args()

    if not os.environ.get("OPENAI_API_KEY"):
        print("ERROR: 请先设置 OPENAI_API_KEY 环境变量。", file=sys.stderr)
        return 1

    try:
        repo_root = git_root()
    except Exception as e:
        print(f"ERROR: 无法定位 Git 仓库：{e}", file=sys.stderr)
        return 1

    try:
        changed_files = get_changed_files(args.base)
    except Exception as e:
        print(f"ERROR: 获取 diff 失败：{e}", file=sys.stderr)
        return 1

    changed_files = [f for f in changed_files if not is_ignored_path(f)]
    if not changed_files:
        print("未检测到需要审查的变更文件。")
        return 0

    changed_files = changed_files[: args.max_files]

    client = OpenAI()
    repo_context = collect_repo_context(repo_root)

    results: List[Dict[str, Any]] = []
    patch_chunks: List[str] = []

    print(f"开始审查 {len(changed_files)} 个文件，基线：{args.base}")
    print(f"使用模型：{args.model}")
    print("-" * 60)

    for i, rel_path in enumerate(changed_files, 1):
        abs_path = repo_root / rel_path
        if not abs_path.exists():
            print(f"[{i}/{len(changed_files)}] 跳过不存在文件：{rel_path}")
            continue

        file_text = read_text_file(abs_path, limit=MAX_FILE_CHARS)
        if file_text is None:
            print(f"[{i}/{len(changed_files)}] 跳过二进制/不可读文件：{rel_path}")
            continue

        diff_text = get_git_diff_for_file(args.base, rel_path)

        print(f"[{i}/{len(changed_files)}] 审查中：{rel_path}")
        try:
            result = review_single_file(
                client=client,
                model=args.model,
                repo_context=repo_context,
                rel_path=rel_path,
                diff_text=diff_text,
                file_text=file_text,
            )
        except Exception as e:
            print(f"  -> 审查失败：{e}")
            result = {
                "file": rel_path,
                "overall": f"审查失败：{e}",
                "findings": [],
            }

        results.append(result)

        findings = result.get("findings", [])
        if not args.no_patch and findings:
            try:
                patch = generate_patch_for_file(
                    client=client,
                    model=args.model,
                    rel_path=rel_path,
                    file_text=file_text,
                    findings=findings,
                )
                if patch.strip():
                    patch_chunks.append(
                        f"# ===== {rel_path} =====\n{patch.strip()}\n"
                    )
            except Exception as e:
                patch_chunks.append(f"# ===== {rel_path} =====\n# patch generation failed: {e}\n")

    # 输出 JSON
    out_json_path = repo_root / args.json_out
    out_json_path.parent.mkdir(parents=True, exist_ok=True)
    with out_json_path.open("w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)

    # 输出 patch
    patch_text = "\n".join(patch_chunks).strip()
    if args.no_patch:
        patch_text = ""

    out_patch_path = repo_root / args.patch_out
    out_patch_path.parent.mkdir(parents=True, exist_ok=True)
    with out_patch_path.open("w", encoding="utf-8") as f:
        f.write(patch_text)

    # 输出 Markdown
    report_md = build_markdown_report(repo_root, args.base, results, patch_text)
    out_md_path = repo_root / args.out
    out_md_path.parent.mkdir(parents=True, exist_ok=True)
    with out_md_path.open("w", encoding="utf-8") as f:
        f.write(report_md)

    # 控制台摘要
    total_findings = sum(len(r.get("findings", [])) for r in results)
    high_count = 0
    critical_count = 0
    for r in results:
        for f in r.get("findings", []):
            sev = str(f.get("severity", "")).lower()
            if sev == "high":
                high_count += 1
            elif sev == "critical":
                critical_count += 1

    print("-" * 60)
    print("审查完成。")
    print(f"Markdown 报告：{out_md_path}")
    print(f"JSON 报告：{out_json_path}")
    print(f"Patch 文件：{out_patch_path}")
    print(f"问题总数：{total_findings}（critical={critical_count}, high={high_count}）")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())