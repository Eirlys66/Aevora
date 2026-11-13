"""Aevora 后端应用包。

模块划分（模块化单体的领域切分，首期只实现 workspace 领域）：
    app.api        HTTP 路由层，只做参数校验与编排，不承载业务规则
    app.services   领域服务层，事务边界与业务不变量都在这里
    app.executor   执行器契约与（未来的）适配器实现
    app.db         SQLite 连接、事务、迁移入口
"""

__version__ = "0.1.0"
