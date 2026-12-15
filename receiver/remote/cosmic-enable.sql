-- Context: AirBear clients use device keys. Receivers hold the account session.
-- Apply to each Cosmic deployment with Wrangler D1 execute --remote --file.
-- Apple Services ID and key settings are configured separately after Apple registers them.
INSERT INTO apps (id, project_id, bundle_id, name, platforms, channels, auth_scheme, created_at)
VALUES ('airbear-receiver', 'airbear', 'com.acgao.airbear.receiver', 'AirBear Receiver',
        '["linux"]', '["linux-package"]', 'airbear-receiver-auth', unixepoch() * 1000)
ON CONFLICT(id) DO UPDATE SET name = excluded.name, platforms = excluded.platforms,
  channels = excluded.channels, auth_scheme = excluded.auth_scheme;

INSERT INTO settings (project_id, key, value, updated_at) VALUES
  ('airbear', 'remote.enabled', 'true', unixepoch() * 1000),
  ('airbear', 'remote.sponsoredDevices', 'true', unixepoch() * 1000),
  ('airbear', 'remote.hostApps', '["airbear-receiver"]', unixepoch() * 1000)
ON CONFLICT(project_id, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;

UPDATE config_revision SET revision = revision + 1, updated_at = unixepoch() * 1000 WHERE id = 1;
