"""Run only Elysium's existing public-web implementation inside a Worker branch."""
import asyncio
import json
import sys
from contextlib import redirect_stdout
from types import SimpleNamespace


async def main() -> None:
    request = json.load(sys.stdin)
    # The wire has exactly one JSON reply, including when an imported plugin initializes logging.
    with redirect_stdout(sys.stderr):
        from plugins.life_engine.core.config import LifeEngineConfig
        from plugins.life_engine.tools.web_tools import WEB_TOOLS

        options = request.get("options", {})
        web_config = LifeEngineConfig.WebSection(**options, deepseek_api_key_env="DEEPSEEK_WEB_API_KEY",
                                                 deepseek_api_key_file="")
        config = LifeEngineConfig.model_construct(web=web_config)
        tool = next(tool for tool in WEB_TOOLS if tool.tool_name == request["name"])
        success, result = await tool(SimpleNamespace(config=config)).execute(**request["args"])
    print(json.dumps({"success": success, **result}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
