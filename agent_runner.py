#!/usr/bin/env python3
"""
通用自动化框架入口（Python 版本）：
- 创建/维护可配置的临时工作区目录
- 调用 Claude Code headless / 其他 CLI 提供者
- 预留多 API 提供者扩展点（GPT、DeepSeek 等）
- 将运行状态记录到 JSON（成功/失败均记录）
- 运行结束后输出状态摘要，方便下一步流程读取 JSON
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_CONFIG = SCRIPT_DIR / "config" / "framework.config.json"
PLACEHOLDER_PATTERN = re.compile(r"\{\{(.*?)\}\}")


def main() -> None:
    args = parse_args()
    config_path = Path(args.config).expanduser().resolve() if args.config else DEFAULT_CONFIG
    config = load_json(config_path)

    root_dir = Path(args.root_dir or config.get("defaultRoot", "./workspace_temp")).expanduser().resolve()
    directories = config.get("directories", [])
    ensure_workspace(root_dir, directories)

    status_file = root_dir / config.get("statusFile", "state/run-state.json")
    ensure_status_file(status_file)

    selected_providers = resolve_providers(args.providers, config)
    context = create_context(root_dir, directories)

    hydrate_mcp_templates(selected_providers, config.get("providers", {}), context)

    for provider_name in selected_providers:
        provider = config.get("providers", {}).get(provider_name)
        if not provider:
            print(f"[warn] provider {provider_name} 未在配置中定义，已跳过。")
            continue

        run_record = create_run_record(provider_name, root_dir)
        append_run(status_file, run_record)

        try:
            if provider.get("runner") == "cli":
                result = execute_cli_provider(provider, context)
            else:
                result = execute_api_provider(provider, context)

            run_record.update(
                {
                    "status": result.get("status", "succeeded"),
                    "details": result.get("details"),
                    "finishedAt": utcnow_iso(),
                    "output": result.get("outputPath"),
                }
            )
        except Exception as exc:  # pylint: disable=broad-except
            run_record.update({"status": "failed", "finishedAt": utcnow_iso(), "error": str(exc)})
            print(f"[error] provider {provider_name} 失败：{exc}", file=sys.stderr)

        update_run(status_file, run_record)

    summarize(status_file)
    snapshot = export_last_run_snapshot(status_file)
    if snapshot:
        print(f"\n[last-run] JSON 快照已写入：{snapshot}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="自动化代理运行器（Python）")
    parser.add_argument("--config", help="自定义配置文件路径")
    parser.add_argument("--rootDir", dest="root_dir", help="覆盖默认临时工作根目录")
    parser.add_argument(
        "--providers",
        help="指定要运行的 provider，逗号分隔",
    )
    return parser.parse_args()


def load_json(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as fp:
        return json.load(fp)


def ensure_workspace(root_dir: Path, directories: Iterable[str]) -> None:
    root_dir.mkdir(parents=True, exist_ok=True)
    for directory in directories:
        (root_dir / directory).mkdir(parents=True, exist_ok=True)


def ensure_status_file(status_file: Path) -> None:
    status_file.parent.mkdir(parents=True, exist_ok=True)
    if not status_file.exists():
        with status_file.open("w", encoding="utf-8") as fp:
            json.dump({"runs": []}, fp, indent=2, ensure_ascii=False)


def resolve_providers(override: str | None, config: Dict[str, Any]) -> List[str]:
    if override:
        return [name.strip() for name in override.split(",") if name.strip()]
    defaults = config.get("defaultProviders")
    if isinstance(defaults, list) and defaults:
        return defaults
    return list((config.get("providers") or {}).keys())


def create_context(root_dir: Path, directories: Iterable[str]) -> Dict[str, str]:
    context: Dict[str, str] = {"rootDir": str(root_dir), "timestamp": utcnow_iso()}
    for directory in directories:
        context[directory] = str(root_dir / directory)
    return context


def hydrate_mcp_templates(selected: Iterable[str], providers: Dict[str, Any], context: Dict[str, str]) -> None:
    for name in selected:
        provider = providers.get(name)
        if not provider:
            continue
        template_path = provider.get("mcpConfig")
        if not template_path:
            continue

        absolute_template = resolve_repo_path(template_path)
        if not absolute_template or not absolute_template.exists():
            print(f"[warn] 未找到 MCP 模板：{template_path}")
            continue

        target_base = Path(context.get("configs") or context["rootDir"])
        target_base.mkdir(parents=True, exist_ok=True)
        target_path = target_base / f"{name}.mcp.generated.json"

        raw_template = absolute_template.read_text(encoding="utf-8")
        hydrated = replace_placeholders(raw_template, context)
        target_path.write_text(hydrated, encoding="utf-8")

        provider["__hydratedMcpPath"] = str(target_path)


def create_run_record(provider_name: str, root_dir: Path) -> Dict[str, Any]:
    identifier = f"{provider_name}-{int(time.time() * 1000)}"
    return {
        "id": identifier,
        "provider": provider_name,
        "status": "running",
        "createdAt": utcnow_iso(),
        "workspace": str(root_dir),
    }


def append_run(status_file: Path, run_record: Dict[str, Any]) -> None:
    status = load_json(status_file)
    status.setdefault("runs", []).append(run_record)
    with status_file.open("w", encoding="utf-8") as fp:
        json.dump(status, fp, indent=2, ensure_ascii=False)


def update_run(status_file: Path, run_record: Dict[str, Any]) -> None:
    status = load_json(status_file)
    runs = status.setdefault("runs", [])
    for idx, entry in enumerate(runs):
        if entry.get("id") == run_record["id"]:
            runs[idx] = run_record
            break
    with status_file.open("w", encoding="utf-8") as fp:
        json.dump(status, fp, indent=2, ensure_ascii=False)


def execute_cli_provider(provider: Dict[str, Any], context: Dict[str, str]) -> Dict[str, Any]:
    env_from_file = load_env_file(provider.get("envFile"))
    command_template = provider.get("commandTemplate", "")
    command = replace_placeholders(
        command_template,
        {**context, "mcpConfig": provider.get("__hydratedMcpPath") or provider.get("mcpConfig", "")},
    )

    logs_dir = Path(context.get("logs") or Path(context["rootDir"]) / "logs")
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"{int(time.time())}-{provider.get('type', 'cli')}.log"

    print(f"[info] 执行 CLI provider：{command}")

    env = os.environ.copy()
    env.update(env_from_file)

    with log_path.open("wb") as log_file:
        process = subprocess.Popen(
            command,
            shell=True,
            cwd=context["rootDir"],
            env=env,
            stdout=log_file,
            stderr=log_file,
        )
        return_code = process.wait()

    if return_code != 0:
        raise RuntimeError(f"CLI 退出码 {return_code}，日志：{log_path}")

    return {"status": "succeeded", "details": f"退出码 {return_code}", "outputPath": str(log_path)}


def execute_api_provider(provider: Dict[str, Any], context: Dict[str, str]) -> Dict[str, Any]:
    provider_type = (provider.get("type") or "api").lower()
    if provider_type in {"openai", "deepseek"}:
        return run_openai_style_provider(provider, context)
    return write_placeholder_api(provider, context, "pending", "API runner 预留占位（尚未发起真实请求）。")


def run_openai_style_provider(provider: Dict[str, Any], context: Dict[str, str]) -> Dict[str, Any]:
    endpoint = provider.get("endpoint")
    if not endpoint:
        return write_placeholder_api(provider, context, "failed", "缺少 endpoint 配置。")

    api_key_var = provider.get("envVar")
    if not api_key_var:
        return write_placeholder_api(provider, context, "skipped", "未配置 envVar，无法读取 API Key。")

    api_key = os.environ.get(api_key_var)
    system_prompt = replace_placeholders(
        provider.get("systemPrompt") or "You are an autonomous agent with full permissions.", context
    )
    user_prompt = replace_placeholders(
        provider.get("userPrompt") or "请根据 {{documents}} / {{datasets}} 的内容完成任务并输出报告。", context
    )
    payload: Dict[str, Any] = {
        "model": provider.get("model"),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": provider.get("temperature", 0.2),
    }
    extra_payload = provider.get("extraPayload")
    if isinstance(extra_payload, dict):
        payload.update(extra_payload)

    metadata = {
        "endpoint": endpoint,
        "model": provider.get("model"),
        "request": payload,
        "timestamp": context["timestamp"],
    }

    if not api_key:
        metadata["note"] = f"缺少环境变量 {api_key_var}，仅写入请求预览。"
        report_path = write_report_file(provider, context, metadata, prefix=f"{provider.get('type', 'api')}-preview")
        return {
            "status": "skipped",
            "details": f"缺少 {api_key_var}，已生成请求预览。",
            "outputPath": str(report_path),
        }

    if not provider.get("callApiWhenKeyPresent", False):
        metadata["note"] = "callApiWhenKeyPresent=false，未发起真实请求。"
        report_path = write_report_file(provider, context, metadata, prefix=f"{provider.get('type', 'api')}-preview")
        return {
            "status": "pending",
            "details": "已生成 API 请求预览（callApiWhenKeyPresent=false）。",
            "outputPath": str(report_path),
        }

    headers = {"Content-Type": "application/json"}
    auth_header = provider.get("authHeader", "Authorization")
    auth_prefix = provider.get("authPrefix", "Bearer ")
    headers[auth_header] = f"{auth_prefix}{api_key}"
    extra_headers = provider.get("extraHeaders")
    if isinstance(extra_headers, dict):
        headers.update(extra_headers)

    timeout = int(provider.get("timeout", 120))
    try:
        status_code, response_payload = perform_http_post(endpoint, payload, headers, timeout)
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        error_payload = {
            **metadata,
            "statusCode": exc.code,
            "error": error_body,
        }
        report_path = write_report_file(provider, context, error_payload, prefix=f"{provider.get('type', 'api')}-error")
        raise RuntimeError(f"API 调用失败：HTTP {exc.code}，详情见 {report_path}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"API 请求异常：{exc}") from exc

    report_payload = {
        **metadata,
        "statusCode": status_code,
        "response": response_payload,
    }
    report_path = write_report_file(provider, context, report_payload, prefix=provider.get("type", "api"))
    return {"status": "succeeded", "details": f"HTTP {status_code}", "outputPath": str(report_path)}


def write_placeholder_api(provider: Dict[str, Any], context: Dict[str, str], status: str, details: str) -> Dict[str, Any]:
    payload = {
        "provider": provider.get("type"),
        "endpoint": provider.get("endpoint"),
        "model": provider.get("model"),
        "details": details,
        "timestamp": context["timestamp"],
    }
    report_path = write_report_file(provider, context, payload, prefix=provider.get("type", "api"))
    return {"status": status, "details": details, "outputPath": str(report_path)}


def write_report_file(
    provider: Dict[str, Any], context: Dict[str, str], payload: Dict[str, Any], prefix: str | None = None
) -> Path:
    reports_dir = Path(context.get("reports") or Path(context["rootDir"]) / "reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    filename_prefix = (prefix or provider.get("type") or "api").replace("/", "-")
    target = reports_dir / f"{filename_prefix}-{int(time.time())}.json"
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return target


def perform_http_post(
    endpoint: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(endpoint, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        status_code = response.getcode()
        body = response.read().decode("utf-8")
    try:
        parsed_body = json.loads(body)
    except json.JSONDecodeError:
        parsed_body = body
    return status_code, parsed_body


def load_env_file(env_file: str | None) -> Dict[str, str]:
    if not env_file:
        return {}
    env_path = resolve_repo_path(env_file)
    if not env_path or not env_path.exists():
        print(f"[warn] 未找到 env 文件：{env_file}")
        return {}
    env: Dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        env[key.strip()] = value.strip()
    return env


def replace_placeholders(template: str, context: Dict[str, Any]) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        return str(context.get(key, ""))

    return PLACEHOLDER_PATTERN.sub(_replace, template)


def resolve_repo_path(candidate: str | None) -> Path | None:
    if not candidate:
        return None
    path = Path(candidate)
    if path.is_absolute():
        return path
    repo_candidate = (REPO_ROOT / path).resolve()
    if repo_candidate.exists():
        return repo_candidate
    return (SCRIPT_DIR / path).resolve()


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def summarize(status_file: Path) -> None:
    status = load_json(status_file)
    runs = status.get("runs", [])
    print(f"\n==== 运行总结（共 {len(runs)} 条）====")
    for run in runs:
        print(f"- [{run.get('status')}] {run.get('provider')} ({run.get('id')}) -> {run.get('output') or '无输出'}")
    if runs:
        print("\n最近一次运行 JSON:")
        print(json.dumps(runs[-1], indent=2, ensure_ascii=False))


def export_last_run_snapshot(status_file: Path) -> Path | None:
    status = load_json(status_file)
    runs = status.get("runs", [])
    if not runs:
        return None
    target = status_file.parent / "last-run.json"
    target.write_text(json.dumps(runs[-1], indent=2, ensure_ascii=False), encoding="utf-8")
    return target


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[warn] 用户中断。")
        sys.exit(130)

