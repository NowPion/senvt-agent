"""Frozen PostgreSQL schema for 0001. Keep revisions independent of live ORM changes."""
import sqlalchemy as sa

schema = sa.MetaData()
deploytargettype = sa.Enum('DOCKER_COMPOSE', 'K8S_MANIFEST', name='deploytargettype')
dutyaction = sa.Enum('CLAIM', 'NOTE', 'TRANSFER', 'RELEASE', name='dutyaction')
environmenttype = sa.Enum('DEV', 'STAGING', 'PROD', name='environmenttype')
incidentstate = sa.Enum('DEDUPLICATING', 'TRIAGING', 'INVESTIGATING', 'PLANNING', 'AWAITING_APPROVAL', 'EXECUTING', 'VERIFYING', 'RESOLVED', 'ESCALATED', name='incidentstate')
releasestatus = sa.Enum('SUCCEEDED', 'FAILED', 'ROLLED_BACK', name='releasestatus')
remediationactiontype = sa.Enum('APP_ROLLBACK_RELEASE', 'K8S_ROLLOUT_RESTART', 'K8S_SCALE_DEPLOYMENT', 'K8S_DELETE_POD', 'K8S_CORDON_NODE', 'DOCKER_RESTART_CONTAINER', 'HOST_SYSTEMCTL_RESTART', 'HOST_CLEAN_LOG_DIR', 'HOST_CUSTOM_COMMAND', name='remediationactiontype')
risklevel = sa.Enum('L0_READONLY', 'L1_LOW_RISK', 'L2_HIGH_RISK', 'L3_FORBIDDEN', name='risklevel')
ticketstatus = sa.Enum('PENDING', 'APPROVED', 'REJECTED', 'ESCALATED', 'EXPIRED', name='ticketstatus')

sa.Table('alert_clocks', schema,
    sa.Column('key', sa.String(), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
    sa.PrimaryKeyConstraint('key')
)

sa.Table('alert_notification_webhooks', schema,
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('provider', sa.String(), nullable=False),
    sa.Column('url', sa.String(), nullable=False),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('approval_tickets', schema,
    sa.Column('incident_id', sa.Uuid(), nullable=False),
    sa.Column('action_type', remediationactiontype, nullable=False),
    sa.Column('action_payload', sa.JSON(), nullable=False),
    sa.Column('payload_sha256', sa.String(), nullable=False),
    sa.Column('display_command', sa.String(), nullable=False),
    sa.Column('rollback_hint', sa.String(), nullable=False),
    sa.Column('env', environmenttype, nullable=False),
    sa.Column('baseline_fingerprint', sa.String(), nullable=False),
    sa.Column('status', ticketstatus, nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('approver', sa.String(), nullable=True),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('rejection_guidance', sa.String(), nullable=True),
    sa.Column('token_jti', sa.String(), nullable=True),
    sa.Column('token_consumed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_approval_tickets_incident_id', schema.tables['approval_tickets'].c.incident_id)
sa.Index('ix_approval_tickets_status', schema.tables['approval_tickets'].c.status)

sa.Table('audit_logs', schema,
    sa.Column('incident_id', sa.Uuid(), nullable=True),
    sa.Column('ticket_id', sa.Uuid(), nullable=True),
    sa.Column('actor', sa.String(), nullable=False),
    sa.Column('approver', sa.String(), nullable=True),
    sa.Column('risk_level', risklevel, nullable=False),
    sa.Column('action_type', sa.String(), nullable=False),
    sa.Column('target_summary', sa.String(), nullable=False),
    sa.Column('command_summary', sa.String(), nullable=False),
    sa.Column('succeeded', sa.Boolean(), nullable=False),
    sa.Column('output', sa.String(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_audit_logs_incident_id', schema.tables['audit_logs'].c.incident_id)
sa.Index('ix_audit_logs_ticket_id', schema.tables['audit_logs'].c.ticket_id)

sa.Table('automation_daily_reports', schema,
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('timezone', sa.String(), nullable=False),
    sa.Column('facts', sa.JSON(), nullable=False),
    sa.Column('result', sa.JSON(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('automation_reviews', schema,
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('source_id', sa.Uuid(), nullable=False),
    sa.Column('title', sa.String(), nullable=False),
    sa.Column('state', sa.String(), nullable=False),
    sa.Column('summary', sa.String(), nullable=False),
    sa.Column('analysis', sa.String(), nullable=False),
    sa.Column('next_steps', sa.JSON(), nullable=False),
    sa.Column('unknowns', sa.JSON(), nullable=False),
    sa.Column('evidence', sa.JSON(), nullable=False),
    sa.Column('evidence_ids', sa.JSON(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('cluster_approval_tickets', schema,
    sa.Column('cluster_id', sa.Uuid(), nullable=False),
    sa.Column('action_type', sa.String(), nullable=False),
    sa.Column('action_payload', sa.JSON(), nullable=False),
    sa.Column('payload_sha256', sa.String(), nullable=False),
    sa.Column('display_command', sa.String(), nullable=False),
    sa.Column('rollback_hint', sa.String(), nullable=False),
    sa.Column('env', environmenttype, nullable=False),
    sa.Column('baseline_fingerprint', sa.String(), nullable=False),
    sa.Column('status', ticketstatus, nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('approver', sa.String(), nullable=True),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('rejection_guidance', sa.String(), nullable=True),
    sa.Column('token_jti', sa.String(), nullable=True),
    sa.Column('token_consumed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_cluster_approval_tickets_cluster_id', schema.tables['cluster_approval_tickets'].c.cluster_id)
sa.Index('ix_cluster_approval_tickets_status', schema.tables['cluster_approval_tickets'].c.status)

sa.Table('credential_secrets', schema,
    sa.Column('encrypted_blob', sa.LargeBinary(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('database_connections', schema,
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('engine', sa.String(), nullable=False),
    sa.Column('host', sa.String(), nullable=False),
    sa.Column('port', sa.Integer(), nullable=False),
    sa.Column('username', sa.String(), nullable=False),
    sa.Column('database', sa.String(), nullable=False),
    sa.Column('tls', sa.Boolean(), nullable=False),
    sa.Column('encrypted_password', sa.LargeBinary(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('incident_opening_evidence', schema,
    sa.Column('incident_id', sa.Uuid(), nullable=False),
    sa.Column('data', sa.JSON(), nullable=False),
    sa.PrimaryKeyConstraint('incident_id')
)

sa.Table('inspection_runs', schema,
    sa.Column('thresholds', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('touched_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('monitor_settings', schema,
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('cpu_pct', sa.Double(), nullable=False),
    sa.Column('memory_pct', sa.Double(), nullable=False),
    sa.Column('disk_pct', sa.Double(), nullable=False),
    sa.Column('load_per_core', sa.Double(), nullable=False),
    sa.Column('failure_count', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('schedules', schema,
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('rule', sa.JSON(), nullable=False),
    sa.Column('inspection', sa.JSON(), nullable=True),
    sa.Column('retention', sa.Integer(), nullable=True),
    sa.Column('next_run_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_schedules_due', schema.tables['schedules'].c.kind, schema.tables['schedules'].c.next_run_at)

sa.Table('worker_progress', schema,
    sa.Column('id', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('beats', sa.JSON(), nullable=False),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('asset_hosts', schema,
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('ip', sa.String(), nullable=False),
    sa.Column('port', sa.Integer(), nullable=False),
    sa.Column('username', sa.String(), nullable=False),
    sa.Column('auth_type', sa.String(), nullable=False),
    sa.Column('use_sudo', sa.Boolean(), nullable=False),
    sa.Column('env', environmenttype, nullable=False),
    sa.Column('secret_id', sa.Uuid(), nullable=False),
    sa.Column('host_key_fingerprint', sa.String(), nullable=True),
    sa.Column('capabilities', sa.JSON(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['secret_id'], ['credential_secrets.id']),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_asset_hosts_ip', schema.tables['asset_hosts'].c.ip)

sa.Table('asset_k8s_clusters', schema,
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('env', environmenttype, nullable=False),
    sa.Column('allowed_namespaces', sa.JSON(), nullable=False),
    sa.Column('diagnostic_secret_id', sa.Uuid(), nullable=False),
    sa.Column('executor_secret_id', sa.Uuid(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['diagnostic_secret_id'], ['credential_secrets.id']),
    sa.ForeignKeyConstraint(['executor_secret_id'], ['credential_secrets.id']),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('asset_registries', schema,
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('url', sa.String(), nullable=False),
    sa.Column('username', sa.String(), nullable=False),
    sa.Column('secret_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['secret_id'], ['credential_secrets.id']),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('database_catalogs', schema,
    sa.Column('profile_id', sa.Uuid(), nullable=False),
    sa.Column('names', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['profile_id'], ['database_connections.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('profile_id')
)

sa.Table('inspection_items', schema,
    sa.Column('run_id', sa.Uuid(), nullable=False),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('target_id', sa.Uuid(), nullable=False),
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('env', sa.String(), nullable=True),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('summary', sa.String(), nullable=False),
    sa.Column('checked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('duration_ms', sa.Integer(), nullable=True),
    sa.Column('previous_status', sa.String(), nullable=True),
    sa.Column('previous_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('metrics', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['run_id'], ['inspection_runs.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('run_id', 'position')
)
sa.Index('ix_inspection_target', schema.tables['inspection_items'].c.kind, schema.tables['inspection_items'].c.target_id, schema.tables['inspection_items'].c.checked_at)

sa.Table('schedule_backups', schema,
    sa.Column('schedule_id', sa.Uuid(), nullable=False),
    sa.Column('database_id', sa.Uuid(), nullable=True),
    sa.Column('database_name', sa.String(), nullable=True),
    sa.Column('database', sa.String(), nullable=True),
    sa.Column('target_identity', sa.String(), nullable=True),
    sa.Column('replica_directory', sa.String(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['schedule_id'], ['schedules.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('schedule_id')
)

sa.Table('schedule_runs', schema,
    sa.Column('schedule_id', sa.Uuid(), nullable=False),
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('timezone', sa.String(), nullable=False),
    sa.Column('trigger', sa.String(), nullable=False),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('message', sa.String(), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('report_id', sa.Uuid(), nullable=True),
    sa.Column('backup_path', sa.String(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['report_id'], ['inspection_runs.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_schedule_runs_active', schema.tables['schedule_runs'].c.kind, schema.tables['schedule_runs'].c.status, schema.tables['schedule_runs'].c.created_at)

sa.Table('asset_datasources', schema,
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('url', sa.String(), nullable=False),
    sa.Column('host_id', sa.Uuid(), nullable=True),
    sa.Column('cluster_id', sa.Uuid(), nullable=True),
    sa.Column('secret_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['cluster_id'], ['asset_k8s_clusters.id']),
    sa.ForeignKeyConstraint(['host_id'], ['asset_hosts.id']),
    sa.ForeignKeyConstraint(['secret_id'], ['credential_secrets.id']),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('database_ssh_routes', schema,
    sa.Column('profile_id', sa.Uuid(), nullable=False),
    sa.Column('host_id', sa.Uuid(), nullable=False),
    sa.Column('target', sa.String(), nullable=False),
    sa.Column('network', sa.String(), nullable=True),
    sa.ForeignKeyConstraint(['host_id'], ['asset_hosts.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['profile_id'], ['database_connections.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('profile_id')
)
sa.Index('ix_database_ssh_routes_host_id', schema.tables['database_ssh_routes'].c.host_id)

sa.Table('k8s_monitor_targets', schema,
    sa.Column('cluster_id', sa.Uuid(), nullable=False),
    sa.Column('namespace', sa.String(length=63), nullable=False),
    sa.Column('next_due', sa.DateTime(timezone=True), nullable=True),
    sa.Column('lease_started', sa.DateTime(timezone=True), nullable=True),
    sa.Column('lease_id', sa.Uuid(), nullable=True),
    sa.Column('last_scheduled_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('restart_counts', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['cluster_id'], ['asset_k8s_clusters.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('cluster_id', 'namespace')
)
sa.Index('ix_k8s_monitor_targets_next_due', schema.tables['k8s_monitor_targets'].c.next_due)

sa.Table('monitor_targets', schema,
    sa.Column('host_id', sa.Uuid(), nullable=False),
    sa.Column('next_due', sa.DateTime(timezone=True), nullable=True),
    sa.Column('lease_started', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['host_id'], ['asset_hosts.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('host_id')
)
sa.Index('ix_monitor_targets_next_due', schema.tables['monitor_targets'].c.next_due)

sa.Table('schedule_run_results', schema,
    sa.Column('run_id', sa.Uuid(), nullable=False),
    sa.Column('generated', sa.Boolean(), nullable=False),
    sa.Column('verified', sa.Boolean(), nullable=False),
    sa.Column('replica_verified', sa.Boolean(), nullable=True),
    sa.Column('details', sa.String(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['run_id'], ['schedule_runs.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('run_id')
)

sa.Table('applications', schema,
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('slug', sa.String(), nullable=False),
    sa.Column('env', environmenttype, nullable=False),
    sa.Column('target_type', deploytargettype, nullable=False),
    sa.Column('host_id', sa.Uuid(), nullable=True),
    sa.Column('cluster_id', sa.Uuid(), nullable=True),
    sa.Column('registry_id', sa.Uuid(), nullable=True),
    sa.Column('datasource_id', sa.Uuid(), nullable=True),
    sa.Column('namespace', sa.String(), nullable=False),
    sa.Column('healthcheck_url', sa.String(), nullable=True),
    sa.Column('active_version', sa.Integer(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['cluster_id'], ['asset_k8s_clusters.id']),
    sa.ForeignKeyConstraint(['datasource_id'], ['asset_datasources.id']),
    sa.ForeignKeyConstraint(['host_id'], ['asset_hosts.id']),
    sa.ForeignKeyConstraint(['registry_id'], ['asset_registries.id']),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('slug')
)

sa.Table('k8s_monitor_alert_states', schema,
    sa.Column('cluster_id', sa.Uuid(), nullable=False),
    sa.Column('namespace', sa.String(length=63), nullable=False),
    sa.Column('rule', sa.String(), nullable=False),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('abnormal_count', sa.Integer(), nullable=False),
    sa.Column('normal_count', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['cluster_id', 'namespace'], ['k8s_monitor_targets.cluster_id', 'k8s_monitor_targets.namespace'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('cluster_id', 'namespace', 'rule')
)

sa.Table('k8s_monitor_samples', schema,
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('cluster_id', sa.Uuid(), nullable=False),
    sa.Column('namespace', sa.String(length=63), nullable=False),
    sa.Column('sampled_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('manual', sa.Boolean(), nullable=False),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('pods_status', sa.String(), nullable=False),
    sa.Column('deployments_status', sa.String(), nullable=False),
    sa.Column('nodes_status', sa.String(), nullable=False),
    sa.Column('events_status', sa.String(), nullable=False),
    sa.Column('snapshot', sa.JSON(), nullable=False),
    sa.Column('error', sa.String(length=256), nullable=True),
    sa.ForeignKeyConstraint(['cluster_id', 'namespace'], ['k8s_monitor_targets.cluster_id', 'k8s_monitor_targets.namespace'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_k8s_monitor_recent', schema.tables['k8s_monitor_samples'].c.cluster_id, schema.tables['k8s_monitor_samples'].c.namespace, schema.tables['k8s_monitor_samples'].c.sampled_at)
sa.Index('ix_k8s_monitor_samples_sampled_at', schema.tables['k8s_monitor_samples'].c.sampled_at)

sa.Table('monitor_alert_states', schema,
    sa.Column('host_id', sa.Uuid(), nullable=False),
    sa.Column('metric', sa.String(), nullable=False),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('above_count', sa.Integer(), nullable=False),
    sa.Column('below_count', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['host_id'], ['monitor_targets.host_id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('host_id', 'metric')
)

sa.Table('monitor_points', schema,
    sa.Column('host_id', sa.Uuid(), nullable=False),
    sa.Column('sampled_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('cpu_pct', sa.Double(), nullable=True),
    sa.Column('memory_pct', sa.Double(), nullable=True),
    sa.Column('disk_pct', sa.Double(), nullable=True),
    sa.Column('load_per_core', sa.Double(), nullable=True),
    sa.Column('rx_bps', sa.Double(), nullable=True),
    sa.Column('tx_bps', sa.Double(), nullable=True),
    sa.Column('error', sa.String(), nullable=True),
    sa.ForeignKeyConstraint(['host_id'], ['monitor_targets.host_id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('host_id', 'sampled_at')
)
sa.Index('ix_monitor_points_sampled_at', schema.tables['monitor_points'].c.sampled_at)

sa.Table('application_health', schema,
    sa.Column('app_id', sa.Uuid(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('checked_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('healthy', sa.Boolean(), nullable=False),
    sa.Column('detail', sa.String(), nullable=False),
    sa.ForeignKeyConstraint(['app_id'], ['applications.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_id')
)

sa.Table('application_health_samples', schema,
    sa.Column('app_id', sa.Uuid(), nullable=False),
    sa.Column('checked_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('elapsed_ms', sa.Integer(), nullable=False),
    sa.Column('healthy', sa.Boolean(), nullable=False),
    sa.Column('detail', sa.String(), nullable=False),
    sa.ForeignKeyConstraint(['app_id'], ['applications.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_id', 'checked_at', 'version')
)

sa.Table('application_probe_state', schema,
    sa.Column('app_id', sa.Uuid(), nullable=False),
    sa.Column('changed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('consecutive_failures', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['app_id'], ['applications.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_id')
)

sa.Table('copilot_sessions', schema,
    sa.Column('title', sa.String(), nullable=False),
    sa.Column('host_id', sa.Uuid(), nullable=True),
    sa.Column('app_id', sa.Uuid(), nullable=True),
    sa.Column('cluster_id', sa.Uuid(), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['app_id'], ['applications.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['cluster_id'], ['asset_k8s_clusters.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['host_id'], ['asset_hosts.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
)

sa.Table('deployment_releases', schema,
    sa.Column('app_id', sa.Uuid(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('status', releasestatus, nullable=False),
    sa.Column('rollback_from_version', sa.Integer(), nullable=True),
    sa.Column('encrypted_snapshot', sa.LargeBinary(), nullable=False),
    sa.Column('masked_artifact', sa.String(), nullable=False),
    sa.Column('artifact_unified_diff', sa.String(), nullable=False),
    sa.Column('secret_hashes', sa.JSON(), nullable=False),
    sa.Column('secret_change_flags', sa.JSON(), nullable=False),
    sa.Column('operator', sa.String(), nullable=False),
    sa.Column('note', sa.String(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['app_id'], ['applications.id']),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('app_id', 'version')
)
sa.Index('ix_deployment_releases_app_id', schema.tables['deployment_releases'].c.app_id)

sa.Table('incidents', schema,
    sa.Column('title', sa.String(), nullable=False),
    sa.Column('source', sa.String(), nullable=False),
    sa.Column('state', incidentstate, nullable=False),
    sa.Column('env', environmenttype, nullable=False),
    sa.Column('dedup_key', sa.String(), nullable=True),
    sa.Column('app_id', sa.Uuid(), nullable=True),
    sa.Column('host_id', sa.Uuid(), nullable=True),
    sa.Column('cluster_id', sa.Uuid(), nullable=True),
    sa.Column('alert_count', sa.Integer(), nullable=False),
    sa.Column('raw_alerts', sa.JSON(), nullable=False),
    sa.Column('user_query', sa.String(), nullable=True),
    sa.Column('rca_report', sa.JSON(), nullable=True),
    sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['app_id'], ['applications.id']),
    sa.ForeignKeyConstraint(['cluster_id'], ['asset_k8s_clusters.id']),
    sa.ForeignKeyConstraint(['host_id'], ['asset_hosts.id']),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_incidents_app_id', schema.tables['incidents'].c.app_id)
sa.Index('ix_incidents_dedup_key', schema.tables['incidents'].c.dedup_key)
sa.Index('ix_incidents_state', schema.tables['incidents'].c.state)

sa.Table('project_file_backups', schema,
    sa.Column('app_id', sa.Uuid(), nullable=False),
    sa.Column('host_id', sa.Uuid(), nullable=False),
    sa.Column('fingerprint', sa.String(), nullable=False),
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('digest', sa.String(), nullable=False),
    sa.Column('encrypted_content', sa.LargeBinary(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['app_id'], ['applications.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_project_file_backups_app_id', schema.tables['project_file_backups'].c.app_id)

sa.Table('agent_run_traces', schema,
    sa.Column('incident_id', sa.Uuid(), nullable=False),
    sa.Column('agent_role', sa.String(), nullable=False),
    sa.Column('tool_name', sa.String(), nullable=False),
    sa.Column('tool_args', sa.JSON(), nullable=False),
    sa.Column('summary', sa.String(), nullable=False),
    sa.Column('output_preview', sa.String(), nullable=False),
    sa.Column('duration_ms', sa.Integer(), nullable=False),
    sa.Column('tokens_used', sa.Integer(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['incident_id'], ['incidents.id']),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_agent_run_traces_incident_id', schema.tables['agent_run_traces'].c.incident_id)

sa.Table('alert_activity', schema,
    sa.Column('incident_id', sa.Uuid(), nullable=False),
    sa.Column('severity', sa.String(), nullable=False),
    sa.Column('detail', sa.String(), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('muted_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('recovering_since', sa.DateTime(timezone=True), nullable=True),
    sa.Column('remind_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['incident_id'], ['incidents.id']),
    sa.PrimaryKeyConstraint('incident_id')
)
sa.Index('ix_alert_activity_remind_at', schema.tables['alert_activity'].c.remind_at)

sa.Table('alert_deliveries', schema,
    sa.Column('incident_id', sa.Uuid(), nullable=False),
    sa.Column('hook_id', sa.Uuid(), nullable=False),
    sa.Column('channel', sa.String(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('title', sa.String(), nullable=False),
    sa.Column('body', sa.String(), nullable=False),
    sa.Column('severity', sa.String(), nullable=False),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('attempt', sa.Integer(), nullable=False),
    sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('history', sa.JSON(), nullable=False),
    sa.Column('note', sa.String(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['incident_id'], ['incidents.id']),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_alert_deliveries_hook_id', schema.tables['alert_deliveries'].c.hook_id)
sa.Index('ix_alert_deliveries_incident_id', schema.tables['alert_deliveries'].c.incident_id)
sa.Index('ix_alert_delivery_due', schema.tables['alert_deliveries'].c.next_attempt_at, schema.tables['alert_deliveries'].c.created_at)

sa.Table('copilot_cluster_targets', schema,
    sa.Column('session_id', sa.Uuid(), nullable=False),
    sa.Column('cluster_id', sa.Uuid(), nullable=False),
    sa.Column('namespace', sa.String(), nullable=False),
    sa.ForeignKeyConstraint(['session_id'], ['copilot_sessions.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('session_id')
)

sa.Table('copilot_messages', schema,
    sa.Column('session_id', sa.Uuid(), nullable=False),
    sa.Column('role', sa.String(), nullable=False),
    sa.Column('content', sa.Text(), nullable=False),
    sa.Column('tool_runs', sa.JSON(), nullable=False),
    sa.Column('proposed_ticket_id', sa.Uuid(), nullable=True),
    sa.Column('duration_ms', sa.Integer(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['session_id'], ['copilot_sessions.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
)
sa.Index('ix_copilot_messages_session_id', schema.tables['copilot_messages'].c.session_id)

sa.Table('copilot_review_cases', schema,
    sa.Column('review_id', sa.Uuid(), nullable=False),
    sa.Column('incident_id', sa.Uuid(), nullable=False),
    sa.Column('scope', sa.String(), nullable=False),
    sa.Column('environment', sa.String(), nullable=False),
    sa.Column('topic', sa.String(), nullable=False),
    sa.Column('detail', sa.String(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['incident_id'], ['incidents.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['review_id'], ['automation_reviews.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('review_id')
)
sa.Index('ix_copilot_review_cases_scope', schema.tables['copilot_review_cases'].c.scope)

sa.Table('incident_duty_events', schema,
    sa.Column('incident_id', sa.Uuid(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('action', dutyaction, nullable=False),
    sa.Column('actor', sa.String(), nullable=False),
    sa.Column('owner', sa.String(), nullable=True),
    sa.Column('note', sa.String(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['incident_id'], ['incidents.id']),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('incident_id', 'revision')
)

sa.Table('release_health', schema,
    sa.Column('release_id', sa.Uuid(), nullable=False),
    sa.Column('checked_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('healthy', sa.Boolean(), nullable=False),
    sa.Column('detail', sa.String(), nullable=False),
    sa.ForeignKeyConstraint(['release_id'], ['deployment_releases.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('release_id')
)

sa.Table('copilot_evaluations', schema,
    sa.Column('message_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('model', sa.String(), nullable=False),
    sa.Column('mode', sa.String(), nullable=False),
    sa.Column('completed', sa.Boolean(), nullable=True),
    sa.Column('multi_agent', sa.Boolean(), nullable=False),
    sa.Column('revised', sa.Boolean(), nullable=False),
    sa.Column('tool_calls', sa.Integer(), nullable=False),
    sa.Column('tool_successes', sa.Integer(), nullable=False),
    sa.Column('memory_enabled', sa.Boolean(), nullable=False),
    sa.Column('memory_hit', sa.Boolean(), nullable=False),
    sa.Column('duration_ms', sa.Integer(), nullable=False),
    sa.Column('total_tokens', sa.BigInteger(), nullable=True),
    sa.Column('clarification', sa.Boolean(), nullable=False),
    sa.Column('can_feedback', sa.Boolean(), nullable=False),
    sa.Column('feedback', sa.String(), nullable=True),
    sa.ForeignKeyConstraint(['message_id'], ['copilot_messages.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('message_id')
)
sa.Index('ix_copilot_evaluations_created_at', schema.tables['copilot_evaluations'].c.created_at)

sa.Table('copilot_memories', schema,
    sa.Column('source_id', sa.Uuid(), nullable=False),
    sa.Column('session_id', sa.Uuid(), nullable=False),
    sa.Column('scope', sa.String(), nullable=False),
    sa.Column('target_label', sa.String(), nullable=False),
    sa.Column('slot', sa.String(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('topic', sa.String(), nullable=False),
    sa.Column('detail', sa.String(), nullable=False),
    sa.Column('schema_name', sa.String(), nullable=True),
    sa.Column('table', sa.String(), nullable=True),
    sa.Column('column', sa.String(), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['source_id'], ['copilot_messages.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('scope', 'slot')
)
sa.Index('ix_copilot_memories_source_id', schema.tables['copilot_memories'].c.source_id)
