#!/usr/bin/env bash
# Deploy the Part IV application to Azure (run in Azure Cloud Shell, bash). Re-uses the Part II/III resource group.
#   bash azure4/deploy_p4.sh rg-insedm-p2-swe
# Creates: App Service plan (B1, Linux) + web app (Python 3.12); app settings from Key Vault; runs migrations and seed.
set -euo pipefail
RG="${1:-rg-insedm-p2-swe}"; LOC="swedencentral"
MYSQL=$(az mysql flexible-server list -g "$RG" --query "[0].name" -o tsv)
KV=$(az keyvault list -g "$RG" --query "[0].name" -o tsv)
ADMIN=$(az mysql flexible-server show -g "$RG" -n "$MYSQL" --query administratorLogin -o tsv)
APP="insedm-app-$(echo "$MYSQL" | sed 's/.*-//')"
echo "MySQL $MYSQL, Key Vault $KV, web app $APP"
az mysql flexible-server start -g "$RG" -n "$MYSQL" 2>/dev/null || true
PW=$(az keyvault secret show --vault-name "$KV" -n mysql-admin-password --query value -o tsv)
SECRET=$(python3 -c "import secrets;print(secrets.token_urlsafe(40))")
az keyvault secret set --vault-name "$KV" -n django-secret-key --value "$SECRET" >/dev/null
# allow Azure services (App Service) to reach MySQL
az mysql flexible-server firewall-rule create -g "$RG" -n "$MYSQL" --rule-name allow-azure --start-ip-address 0.0.0.0 --end-ip-address 0.0.0.0 >/dev/null
az appservice plan create -g "$RG" -n "${APP}-plan" --is-linux --sku B1 -l "$LOC" >/dev/null
az webapp create -g "$RG" -p "${APP}-plan" -n "$APP" --runtime "PYTHON:3.12" >/dev/null
az webapp identity assign -g "$RG" -n "$APP" >/dev/null
PID=$(az webapp identity show -g "$RG" -n "$APP" --query principalId -o tsv)
az role assignment create --assignee "$PID" --role "Key Vault Secrets User" --scope "$(az keyvault show -n "$KV" --query id -o tsv)" >/dev/null || true
KVURI="https://${KV}.vault.azure.net/secrets"
az webapp config appsettings set -g "$RG" -n "$APP" --settings \
  DB_HOST="${MYSQL}.mysql.database.azure.com" DB_NAME=insurance_p3 DB_USER="$ADMIN" DB_SSL=1 \
  DB_PASSWORD="@Microsoft.KeyVault(SecretUri=${KVURI}/mysql-admin-password/)" \
  DJANGO_SECRET_KEY="@Microsoft.KeyVault(SecretUri=${KVURI}/django-secret-key/)" \
  DJANGO_DEBUG=0 DJANGO_ALLOWED_HOSTS=".azurewebsites.net" DJANGO_CSRF_ORIGINS="https://*.azurewebsites.net" \
  LAKE_ROOT=/home/site/lake SCM_DO_BUILD_DURING_DEPLOYMENT=true >/dev/null
az webapp config set -g "$RG" -n "$APP" --startup-file "bash startup.sh" >/dev/null
# package: the Django project + the lake folder the pipeline uses
HERE="$(cd "$(dirname "$0")/.." && pwd)"; TMP=$(mktemp -d)
LAKE_SRC="$HERE/lake_seed"; [ -d "$LAKE_SRC" ] || LAKE_SRC="$HERE/../part3/lake"        # deploy kit or repository layout
FIX_SRC="$HERE/fixtures"; [ -d "$FIX_SRC" ] || FIX_SRC="$HERE/tests/fixtures"
cp -r "$HERE/app/." "$TMP/"; cp -r "$LAKE_SRC" "$TMP/lake_seed"; cp -r "$HERE/data_release" "$TMP/data_release"; cp -r "$FIX_SRC" "$TMP/fixtures"
cat > "$TMP/startup.sh" <<'S'
[ -d /home/site/lake ] || cp -r lake_seed /home/site/lake      # persistent lake under /home (survives restarts)
python manage.py migrate --noinput && python manage.py seed_part4 && python manage.py collectstatic --noinput
gunicorn insurance_app.wsgi --bind=0.0.0.0:8000 --timeout 120 --workers 2
S
(cd "$TMP" && zip -qr ../app.zip .)
az webapp config set -g "$RG" -n "$APP" --always-on true >/dev/null
# the remote build (pip install of pandas / scikit-learn) can outlast the HTTP call: deploy asynchronously, then poll
az webapp deploy -g "$RG" -n "$APP" --src-path "$TMP/../app.zip" --type zip --async true >/dev/null || true
for i in $(seq 1 60); do s=$(az webapp log deployment list -n "$APP" -g "$RG" --query "[0].status" -o tsv); [ "$s" = "4" ] && break
  [ "$s" = "3" ] && { echo "build failed: az webapp log deployment show -n $APP -g $RG"; exit 1; }; sleep 20; done
HOST=$(az webapp show -g "$RG" -n "$APP" --query defaultHostName -o tsv)
echo "waiting for the first start (dependencies, migrations, reference data)..."
for i in $(seq 1 40); do code=$(curl -s -o /dev/null -w "%{http_code}" "https://$HOST/login/"); [ "$code" = "200" ] && break; sleep 15; done
echo "HTTP $code  open: https://$HOST   (demo logins on the sign-in page)"
echo "pipeline: az webapp ssh -g $RG -n $APP  then  python manage.py run_pipeline"
echo "stop costs afterwards: az webapp stop -g $RG -n $APP; az mysql flexible-server stop -g $RG -n $MYSQL"
