"""`python -m jarvis.envcheck`: print the configured brain as key=value lines for scripts.

    provider=ollama
    model=qwen3:8b
    base_url=http://127.0.0.1:11434
    credential=n/a          (claude only: yes | no | extra-missing)

No network call; a credential value is never printed.
"""

from __future__ import annotations

import importlib.util
import sys

from pydantic import ValidationError

from jarvis.config import Settings


def main() -> int:
    try:
        s = Settings()
    except ValidationError as e:
        for err in e.errors():
            print(f"config_error={'.'.join(str(p) for p in err['loc'])}: {err['msg']}")
        return 2
    credential = "n/a"
    if s.llm.provider == "claude":
        if importlib.util.find_spec("anthropic") is None:
            credential = "extra-missing"
        else:
            from jarvis.brain.claude import ClaudeProvider

            p = ClaudeProvider(model=s.llm.model, effort="", max_tokens=1, system_prompt="")
            credential = "yes" if p.credential_present() else "no"
    print(f"provider={s.llm.provider}")
    print(f"model={s.llm.model}")
    print(f"base_url={s.llm.base_url}")
    print(f"credential={credential}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
