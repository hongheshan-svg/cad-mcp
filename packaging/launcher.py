"""安装包入口：无参数 = 托盘程序；serve / doctor / token = cadmcp 命令行（客户端以 stdio 启动服务用同一个程序）。"""
from cadmcp.desktop.app import main

raise SystemExit(main())
