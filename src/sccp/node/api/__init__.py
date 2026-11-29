"""The node HTTP API, split one module per section of the Swagger page.

Each module builds an :class:`fastapi.APIRouter` over one
:class:`~sccp.node.service.NodeService`; :func:`sccp.node.app.create_app`
composes them and owns everything that is not a route (middleware, error
handlers, the lifespan and the explorer mount).
"""
