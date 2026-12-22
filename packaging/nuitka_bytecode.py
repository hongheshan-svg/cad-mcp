"""Nuitka 插件：只把启动程序和授权校验编译成机器码，其余 Python 代码以字节码随包。
全部转成 C 有近 2 GB、两千六百多个文件，在 4 核的打包机上要编译一小时；源代码本来就公开，编译不增加保护。"""
from nuitka.plugins.PluginBase import NuitkaPluginBase

COMPILED = ("__main__", "launcher", "cadmcp.licensing")


class BytecodePackages(NuitkaPluginBase):
    plugin_name = "cadmcp-bytecode"
    plugin_desc = "除授权校验外以字节码随包"

    def decideCompilation(self, module_name):
        name = str(module_name)
        # -preLoad / -postLoad 是 Nuitka 自己生成的小模块，里面的写法只有编译后才成立
        return None if name in COMPILED or name.endswith(("-preLoad", "-postLoad")) else "bytecode"
