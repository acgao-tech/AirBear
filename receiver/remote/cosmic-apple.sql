-- Context: The receiver signs in through AirBear's Apple Services ID.
-- The private key is the APPLE_KEY_airbear Worker secret and is never in this file.
UPDATE apps SET services_id = 'com.acgao.AirTrafficControl.siwa'
WHERE id = 'airbear-receiver' AND project_id = 'airbear';

INSERT INTO settings (project_id, key, value, updated_at) VALUES
  ('airbear', 'apple.teamID', '"TEAMID0000"', unixepoch() * 1000),
  ('airbear', 'apple.keyID', '"KEYID00000"', unixepoch() * 1000),
  ('airbear', 'apple.keySecret', '"APPLE_KEY_airbear"', unixepoch() * 1000)
ON CONFLICT(project_id, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;

UPDATE config_revision SET revision = revision + 1, updated_at = unixepoch() * 1000 WHERE id = 1;
