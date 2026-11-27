"""命令行入口。

将入口放在已安装包内，避免 wheel 依赖仓库根目录的 run.py。
"""

from core.engine.bot import QuantBot


def main() -> None:
    bot = QuantBot()
    bot.run()
