from __future__ import annotations

import argparse
import json
from pathlib import Path

from llm_request_settings import (
    export_llm_reproducibility_config_env,
    export_llm_call_log_env,
    maybe_write_llm_request_settings_log,
    resolve_llm_reproducibility_settings,
)
from src.ejc_core import create_openrouter_client, make_ir


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a fixed-format task intermediate representation (IR) from a raw prompt."
    )
    parser.add_argument(
        "--prompt",
        required=True,
        help="Raw user prompt to convert into a task IR.",
    )
    parser.add_argument(
        "--model",
        required=True,
        help="LLM model name used by the IR generator.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional JSON output path. If omitted, the IR JSON is printed.",
    )
    parser.add_argument(
        "--framework-name",
        default="",
        help="Optional selected framework display name to preserve in scenario_profile.framework.",
    )
    parser.add_argument(
        "--framework-contract",
        default="",
        help="Optional selected framework contract to include as non-task metadata guidance.",
    )
    parser.add_argument(
        "--llm-reproducibility-config",
        default="",
        help="Optional JSON file that overrides the default LLM reproducibility settings.",
    )
    parser.add_argument(
        "--llm-request-settings-log",
        default="",
        help="Optional path to save the resolved LLM request settings used for this IR call.",
    )
    parser.add_argument(
        "--llm-call-log",
        default="",
        help="Optional append-only JSONL path for LLM call timing/token/cost metadata.",
    )
    parser.add_argument("--case-id", default="", help="Optional case id stored as LLM call metadata.")
    parser.add_argument("--variant", default="common_ir", help="Optional variant label stored as LLM call metadata.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    llm_reproducibility_config = args.llm_reproducibility_config
    export_llm_reproducibility_config_env(llm_reproducibility_config)
    export_llm_call_log_env(args.llm_call_log)
    client = create_openrouter_client(stage="ir")
    resolved_settings = resolve_llm_reproducibility_settings(
        model=args.model,
        base_url=client["base_url"],
        stage="ir",
        config_path=llm_reproducibility_config or None,
    )
    maybe_write_llm_request_settings_log(
        log_path=args.llm_request_settings_log,
        resolved_settings=resolved_settings,
        stage="ir",
    )
    ir_payload = make_ir(
        client=client,
        prompt_text=args.prompt,
        model=args.model,
        framework_name=args.framework_name,
        framework_contract=args.framework_contract,
        llm_call_log=args.llm_call_log or None,
        llm_call_metadata={
            "case_id": args.case_id,
            "variant": args.variant,
            "artifact": str(args.output or ""),
        },
    )

    if args.output:
        output_path = Path(args.output).expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(ir_payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
        print(f"Saved task IR to {output_path}")
        return

    print(json.dumps(ir_payload, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    main()
