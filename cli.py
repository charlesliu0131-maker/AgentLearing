import sys

from pydantic import ValidationError

from app.config import Settings


def ping() -> int:
    try:
        settings = Settings()
    except ValidationError:
        print("缺少配置 deepseek_api_key，请在 .env 中设置后重试", file=sys.stderr)
        return 1

    print(f"model={settings.default_model}")
    print(f"base_url={settings.deepseek_base_url}")
    print(f"key={'set' if settings.deepseek_api_key else 'missing'}")
    return 0 if settings.deepseek_api_key else 1


def main() -> int:
    if sys.argv[1:] != ["ping"]:
        print("用法: python cli.py ping", file=sys.stderr)
        return 1
    return ping()


if __name__ == "__main__":
    sys.exit(main())
