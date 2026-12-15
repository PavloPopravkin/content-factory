#!/bin/sh
# Shadow YourHelp factory admin (research/2026-12-15/PLAN-demo-shadow.md, block B2), started by the container
# `cfs-factory` of postiz-cf deploy/compose.shadow.yml. scripts/shadow_yh_refresh.sh replaces the database with a
# fresh import that has no members and no Postiz links, so every start re-creates the one invented admin member
# and its link to the shadow Postiz user, then serves /cf. Every step is idempotent; restart after each refresh.
#
# The shadow Postiz organisation is written only into a private copy of the tenant made here. The shared
# tenants/<slug>/tenant.yaml stays without postiz_org_id and key ref, so the policy API, admin and health watchdog
# of every other deployment that reads it keep treating the tenant as one without Postiz.
#
# Optional CF_ADMIN_IMG_HOSTS (B3): https origins of the photos in the snapshot, space-separated, for example
# "https://yourhelpfund.org.ua". The plan then shows them as thumbnails, loaded by the viewer's browser; unset keeps
# kind tiles. A malformed value stops the admin at start.
set -eu

: "${CF_DB:?}" "${CF_TENANTS_ROOT:?}" "${CF_SHADOW_TENANT:?}" "${CF_SHADOW_MEMBER_TG_USER_ID:?}"
: "${CF_SHADOW_MEMBER_NAME:?}" "${CF_SHADOW_POSTIZ_USER_ID:?}"
: "${CF_SHADOW_POSTIZ_ORG_ID:?}" "${CF_SHADOW_POSTIZ_KEY_REF:?}"

source_tenant="$CF_TENANTS_ROOT/$CF_SHADOW_TENANT"
shadow_root=$(mktemp -d "${TMPDIR:-/tmp}/cfs-tenants.XXXXXXXX")
cp -R "$source_tenant" "$shadow_root/$CF_SHADOW_TENANT"
chmod -R u+w "$shadow_root"  # the source is a read-only bind mount
python - "$shadow_root/$CF_SHADOW_TENANT/tenant.yaml" <<'PY'
import os
import sys

import yaml

path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    config = yaml.safe_load(handle)
config["postiz_org_id"] = os.environ["CF_SHADOW_POSTIZ_ORG_ID"]
config["postiz_api_key_ref"] = os.environ["CF_SHADOW_POSTIZ_KEY_REF"]
with open(path, "w", encoding="utf-8") as handle:
    yaml.safe_dump(config, handle, sort_keys=False, allow_unicode=True)
PY
export CF_TENANTS_ROOT="$shadow_root"

python -m content_factory.cli db migrate
member_id=$(python -m content_factory.cli member add --tenant "$CF_SHADOW_TENANT" \
    --tg-user-id "$CF_SHADOW_MEMBER_TG_USER_ID" --display-name "$CF_SHADOW_MEMBER_NAME" --language uk --role admin)
python -m content_factory.cli admin link-postiz-user --tenant "$CF_SHADOW_TENANT" --member-id "$member_id" \
    --postiz-user "$CF_SHADOW_POSTIZ_USER_ID"
exec python -m uvicorn content_factory.admin.app:app_from_env --factory --host 0.0.0.0 --port 8800 --workers 1
