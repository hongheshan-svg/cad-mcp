"""安装包入口：无参数 = 托盘程序；serve / doctor / token = cadmcp 命令行（客户端以 stdio 启动服务用同一个程序）。"""
from cadmcp.desktop.app import main

if __name__ == "__main__":  # 多进程的子进程会再导入本文件，不加判断会又打开一个桌面窗口
    raise SystemExit(main())
