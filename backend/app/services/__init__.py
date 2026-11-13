"""领域服务层。

约定：
- 每个公开函数自己开连接、自己开事务（``BEGIN IMMEDIATE``）；
- 状态变更与事件追加必须落在同一个事务里；
- 路由层不写 SQL，只调用这里。
"""

from . import authorizations, jobs, messages, projects, proposals, tasks  # noqa: F401
