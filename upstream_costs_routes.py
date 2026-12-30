"""API for the dashboard's upstream summary and the plan links. Registered from
app.py via register_upstream_costs_routes(app, appmod). Admin and finance (the
"manager" role) only, like the dashboard itself."""
from datetime import datetime, timedelta

from flask import jsonify, request
from flask_jwt_extended import jwt_required

import upstream_costs
from tenancy import current_tenant_id, require_module, tenant_query

# A finished read is good for this long before the button starts another.
_REFRESH_COOLDOWN = timedelta(minutes=2)


def register_upstream_costs_routes(app, appmod):
    db = appmod.db
    guard = appmod.admin_or_finance_required()

    def own_provider(provider_id):
        return tenant_query(appmod.UpstreamProvider).filter_by(id=provider_id).first()

    @app.route('/api/upstream-costs', methods=['GET'])
    @jwt_required()
    @guard
    @require_module('upstream_sync')
    def upstream_costs_summary():
        return jsonify(upstream_costs.build_summary(appmod, current_tenant_id()))

    @app.route('/api/upstream-costs/refresh', methods=['POST'])
    @jwt_required()
    @guard
    @require_module('upstream_sync')
    def upstream_costs_refresh():
        """Start reading the upstream pages in the background: all of them, or
        just `provider_id`. The page polls the GET above for the result."""
        body = request.get_json(silent=True) or {}
        wanted, force = body.get('provider_id'), body.get('force') is True
        tid = current_tenant_id()
        providers = tenant_query(appmod.UpstreamProvider).all()
        if wanted is not None:
            providers = [p for p in providers if p.id == wanted]
            if not providers:
                return jsonify({'error': 'Upstream provider not found!'}), 404
        recent = {r.upstream_provider_id for r in tenant_query(appmod.UpstreamRead)
                  if r.status == 'ok' and r.read_at and r.read_at > datetime.utcnow() - _REFRESH_COOLDOWN}
        ids = [p.id for p in providers if upstream_costs.can_read(p) and (force or p.id not in recent)]
        started = [pid for pid in ids if upstream_costs.claim(appmod, tid, pid)]
        if started:
            upstream_costs.spawn_reads(appmod, tid, started)
        return jsonify({'started': started}), 202

    @app.route('/api/upstream-providers/<int:provider_id>/plan-links', methods=['GET'])
    @jwt_required()
    @guard
    @require_module('upstream_sync')
    def get_upstream_plan_links(provider_id):
        provider = own_provider(provider_id)
        if not provider:
            return jsonify({'error': 'Upstream provider not found!'}), 404
        return jsonify(upstream_costs.plan_links_view(appmod, provider))

    @app.route('/api/upstream-providers/<int:provider_id>/plan-links', methods=['PUT'])
    @jwt_required()
    @guard
    @require_module('upstream_sync')
    def put_upstream_plan_links(provider_id):
        provider = own_provider(provider_id)
        if not provider:
            return jsonify({'error': 'Upstream provider not found!'}), 404
        try:
            read_again = upstream_costs.save_plan_links(appmod, provider, request.get_json(silent=True))
            db.session.commit()
        except ValueError as e:
            db.session.rollback()
            return jsonify({'error': str(e)}), 400
        return jsonify({**upstream_costs.plan_links_view(appmod, provider), 'read_again': read_again})
