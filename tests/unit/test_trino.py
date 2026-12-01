# Copyright 2024 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for src/relations/trino.py."""

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

import literals
from graphql import AuthenticationError
from relations.trino import (
    GMS_TOKEN_SECRET_NAME,
    JUJU_MANAGED_KEY,
    TRINO_PASSWORD_SECRET_PREFIX,
    TrinoRelation,
    _build_ingestion_name,
    _build_managed_extra_args,
    _build_recipe,
    _compile_extra_env_vars,
    _extract_catalog_from_name,
    _filter_juju_managed,
    _IngestionParams,
    _is_https,
    _normalize_secret_name,
    _random_daily_schedule,
    _update_ingestion_source,
)

NO_PROXY_ENV: dict = {}
PROXY_ENV = {
    "JUJU_CHARM_HTTP_PROXY": "http://proxy:8080",
    "JUJU_CHARM_HTTPS_PROXY": "http://proxy:8443",
}


class TestHelpers:
    """Tests for module-level helper functions."""

    def test_build_ingestion_name(self):
        """Build canonical name from catalog name."""
        assert _build_ingestion_name("sales") == "[juju] sales-ingestion"

    def test_extract_catalog_from_name(self):
        """Extract catalog name from canonical ingestion name."""
        assert _extract_catalog_from_name("[juju] sales-ingestion") == "sales"

    def test_extract_catalog_from_name_plain(self):
        """Extract from a name without the prefix/suffix gracefully."""
        assert _extract_catalog_from_name("sales") == "sales"

    def test_random_daily_schedule_format(self):
        """Schedule string is a valid 5-field cron within the expected hours."""
        schedule = _random_daily_schedule()
        parts = schedule.split()
        assert len(parts) == 5
        minute = int(parts[0])
        hour = int(parts[1])
        assert 0 <= minute <= 59
        assert hour in {22, 23, 0, 1, 2, 3, 4, 5}

    def test_compile_extra_env_vars_with_proxies(self):
        """Compile extra_env_vars when Juju proxy vars are set."""
        with patch.dict(
            os.environ,
            {
                "JUJU_CHARM_HTTP_PROXY": "http://proxy:8080",
                "JUJU_CHARM_HTTPS_PROXY": "http://proxy:8443",
                "JUJU_CHARM_NO_PROXY": "localhost",
            },
            clear=True,
        ):
            env = _compile_extra_env_vars()
        assert env[JUJU_MANAGED_KEY] == "true"
        assert env["HTTP_PROXY"] == "http://proxy:8080"
        assert env["http_proxy"] == "http://proxy:8080"
        assert env["HTTPS_PROXY"] == "http://proxy:8443"
        assert env["https_proxy"] == "http://proxy:8443"
        assert env["NO_PROXY"] == "localhost"
        assert env["no_proxy"] == "localhost"

    def test_compile_extra_env_vars_without_proxies(self):
        """Compile extra_env_vars when no Juju proxy vars are set."""
        with patch.dict(os.environ, {}, clear=True):
            env = _compile_extra_env_vars()
        assert env == {JUJU_MANAGED_KEY: "true"}

    def test_build_managed_extra_args_structure(self):
        """Build managed extra_args produces a single extra_env_vars entry."""
        with patch.dict(os.environ, {}, clear=True):
            args = _build_managed_extra_args()
        assert len(args) == 1
        assert args[0]["key"] == "extra_env_vars"
        env = json.loads(args[0]["value"])
        assert env[JUJU_MANAGED_KEY] == "true"

    def test_normalize_secret_name(self):
        """Normalize catalog name into a valid DataHub secret name."""
        assert _normalize_secret_name("my-catalog.test") == "JUJU_MANAGED_TRINO_PASSWORD_MY_CATALOG_TEST"

    def test_filter_juju_managed_extra_env_vars_format(self):
        """Filter detects the extra_env_vars JSON format."""
        sources = [
            {
                "urn": "urn:1",
                "name": "[juju] a-ingestion",
                "config": {
                    "extraArgs": [
                        {
                            "key": "extra_env_vars",
                            "value": json.dumps({JUJU_MANAGED_KEY: "true"}),
                        }
                    ]
                },
            },
            {
                "urn": "urn:2",
                "name": "manual-source",
                "config": {"extraArgs": []},
            },
        ]
        result = _filter_juju_managed(sources)
        assert len(result) == 1
        assert result[0]["urn"] == "urn:1"

    def test_filter_juju_managed_skips_non_object_env_vars(self):
        """Filter skips sources whose extra_env_vars is not a JSON object, and keeps the rest."""
        sources = [
            {
                "urn": f"urn:{value}",
                "name": "manual",
                "config": {"extraArgs": [{"key": "extra_env_vars", "value": value}]},
            }
            for value in ("null", "[]", '"text"', "not json", None)
        ]
        sources.append(
            {
                "urn": "urn:managed",
                "name": "[juju] a-ingestion",
                "config": {"extraArgs": [{"key": "extra_env_vars", "value": json.dumps({JUJU_MANAGED_KEY: "true"})}]},
            }
        )
        result = _filter_juju_managed(sources)
        assert [source["urn"] for source in result] == ["urn:managed"]

    def test_filter_juju_managed_empty_extra_args(self):
        """Filter handles sources with no extraArgs gracefully."""
        sources = [
            {"urn": "urn:1", "name": "foo", "config": {}},
            {"urn": "urn:2", "name": "bar", "config": {"extraArgs": None}},
        ]
        result = _filter_juju_managed(sources)
        assert not result

    def test_is_https_port_443(self):
        """Port 443 is detected as HTTPS."""
        assert _is_https("trino.example.com:443") is True

    def test_is_https_non_443_port(self):
        """Non-443 ports are detected as HTTP."""
        assert _is_https("trino:8080") is False
        assert _is_https("trino:8443") is False

    def test_is_https_no_port(self):
        """URL without a port defaults to HTTP."""
        assert _is_https("trino.example.com") is False

    def test_build_recipe_structure(self):
        """Build recipe produces valid JSON with expected keys and secret references."""
        default_pattern = {"allow": [".*"], "deny": []}
        params = _IngestionParams(
            trino_url="trino:443",
            username="user",
            password="pass",  # nosec
            access_token="tok123",
            trino_patterns={
                "schema-pattern": default_pattern,
                "table-pattern": default_pattern,
                "view-pattern": default_pattern,
            },
        )
        recipe_str = _build_recipe("my_catalog", params)
        recipe = json.loads(recipe_str)
        assert recipe["source"]["type"] == "trino"
        assert recipe["source"]["config"]["database"] == "my_catalog"
        assert recipe["source"]["config"]["host_port"] == "trino:443"
        assert recipe["source"]["config"]["username"] == "user"
        assert recipe["source"]["config"]["view_pattern"] == default_pattern
        assert "column_pattern" not in recipe["source"]["config"]
        assert recipe["source"]["config"]["stateful_ingestion"]["enabled"] is True
        assert recipe["source"]["config"]["env"] == "PROD"
        # Credentials use DataHub secret references (HTTPS connection)
        assert recipe["source"]["config"]["password"] == "${JUJU_MANAGED_TRINO_PASSWORD_MY_CATALOG}"
        assert recipe["sink"]["config"]["token"] == f"${{{GMS_TOKEN_SECRET_NAME}}}"

    def test_build_recipe_omits_password_for_http(self):
        """Build recipe omits the password field when the connection is over HTTP."""
        default_pattern = {"allow": [".*"], "deny": []}
        params = _IngestionParams(
            trino_url="trino:8080",
            username="user",
            password="pass",  # nosec
            access_token="tok123",
            trino_patterns={
                "schema-pattern": default_pattern,
                "table-pattern": default_pattern,
                "view-pattern": default_pattern,
            },
        )
        recipe_str = _build_recipe("my_catalog", params)
        recipe = json.loads(recipe_str)
        assert "password" not in recipe["source"]["config"]
        assert recipe["source"]["config"]["host_port"] == "trino:8080"
        assert recipe["source"]["config"]["username"] == "user"


class TestTrinoRelationAuth:
    """Tests for TrinoRelation auth lifecycle properties."""

    def _make_auth_relation(self):
        """Create TrinoRelation with mocked charm for auth tests."""
        with patch("relations.trino.TrinoCatalogRequirer"):
            charm = MagicMock()
            charm.system_client_id = literals.SYSTEM_CLIENT_ID
            charm.system_client_secret = "test-secret"  # nosec B105
            charm.framework = MagicMock()
            charm.on = MagicMock()
            rel = TrinoRelation.__new__(TrinoRelation)
            rel.charm = charm
            rel._access_token = None
        return rel

    def test_access_token_created_when_no_stored(self):
        """Access token is created and persisted when nothing is stored."""
        rel = self._make_auth_relation()
        with (
            patch.object(rel, "_get_stored_access_token", return_value=None),
            patch.object(rel, "_store_access_token") as mock_store,
            patch("graphql.create_access_token", return_value="tok-abc") as mock_create,
        ):
            first = rel.access_token
            second = rel.access_token
            assert first == "tok-abc"
            assert second == "tok-abc"
            mock_create.assert_called_once_with(
                literals.SYSTEM_CLIENT_ID,
                "test-secret",
                actor_urn=literals.SYSTEM_ACTOR_URN,
                name=literals.INGESTION_TOKEN_NAME,
            )
            mock_store.assert_called_once_with("tok-abc")

    def test_access_token_reused_from_store(self):
        """Stored token is reused without calling _create_access_token."""
        rel = self._make_auth_relation()
        with (
            patch.object(rel, "_get_stored_access_token", return_value="stored-tok"),
            patch("graphql.create_access_token") as mock_create,
        ):
            assert rel.access_token == "stored-tok"  # nosec B105
            mock_create.assert_not_called()


class TestTrinoRelationEvents:
    """Tests for TrinoRelation event handlers."""

    def _make_relation(self):
        """Create TrinoRelation with mocked charm and library."""
        with patch("relations.trino.TrinoCatalogRequirer"):
            charm = MagicMock()
            charm.unit.is_leader.return_value = True
            charm._state.is_ready.return_value = True
            charm.framework = MagicMock()
            charm.on = MagicMock()
            rel = TrinoRelation.__new__(TrinoRelation)
            rel.charm = charm
            rel.trino_catalog = MagicMock()
            rel._access_token = None
        return rel

    def test_on_changed_skips_non_leader(self):
        """Changed event is skipped when unit is not leader."""
        rel = self._make_relation()
        rel.charm.unit.is_leader.return_value = False
        event = MagicMock()

        rel._on_trino_catalog_changed(event)

        rel.charm.reconcile.assert_not_called()

    def test_on_broken_skips_non_leader(self):
        """Broken event is skipped when unit is not leader."""
        rel = self._make_relation()
        rel.charm.unit.is_leader.return_value = False
        event = MagicMock()

        rel._on_relation_broken(event)

        rel.charm.reconcile.assert_not_called()


class TestReconciliation:  # pylint: disable=too-many-positional-arguments
    """Tests for ingestion source reconciliation logic."""

    def _make_relation(self):
        """Create TrinoRelation with mocked charm wired for reconciliation."""
        default_pattern = {"allow": [".*"], "deny": []}
        trino_patterns = json.dumps(
            {
                "schema-pattern": default_pattern,
                "table-pattern": default_pattern,
                "view-pattern": default_pattern,
            }
        )
        with patch("relations.trino.TrinoCatalogRequirer"):
            charm = MagicMock()
            charm.unit.is_leader.return_value = True
            charm._state.is_ready.return_value = True
            charm.config = SimpleNamespace(trino_patterns=trino_patterns)
            charm.system_client_id = literals.SYSTEM_CLIENT_ID
            charm.system_client_secret = "test-secret"  # nosec B105
            charm.framework = MagicMock()
            charm.on = MagicMock()
            rel = TrinoRelation.__new__(TrinoRelation)
            rel.charm = charm
            rel.trino_catalog = MagicMock()
            rel._access_token = "test-token"  # nosec B105
        return rel

    @patch("graphql.delete_secret")
    @patch("graphql.delete_ingestion_source")
    @patch("relations.trino._update_ingestion_source")
    @patch("relations.trino._create_ingestion_source")
    @patch("graphql.list_ingestion_sources")
    @patch("graphql.ensure_secret")
    @patch("graphql.list_secrets", return_value={})
    def test_reconcile_creates_missing(
        self, _mock_ls, _mock_es, mock_list, mock_create, mock_update, mock_delete, mock_delete_secret
    ):
        """Reconcile creates ingestion for catalogs not yet present."""
        rel = self._make_relation()
        catalog = SimpleNamespace(name="sales")
        rel.trino_catalog.get_trino_info.return_value = {
            "trino_url": "trino:443",
            "trino_catalogs": [catalog],
        }
        rel.trino_catalog.get_credentials.return_value = ("user", "pass")
        mock_list.return_value = []
        mock_create.return_value = "urn:new"

        rel.reconcile_ingestions()

        mock_create.assert_called_once()
        mock_update.assert_not_called()
        mock_delete.assert_not_called()
        mock_delete_secret.assert_not_called()

    @patch("graphql.delete_secret")
    @patch("graphql.delete_ingestion_source")
    @patch("relations.trino._update_ingestion_source")
    @patch("relations.trino._create_ingestion_source")
    @patch("graphql.list_ingestion_sources")
    @patch("graphql.ensure_secret")
    @patch("graphql.list_secrets", return_value={})
    def test_reconcile_updates_existing(
        self, _mock_ls, _mock_es, mock_list, mock_create, mock_update, mock_delete, mock_delete_secret
    ):
        """Reconcile updates ingestion for catalogs already present."""
        rel = self._make_relation()
        catalog = SimpleNamespace(name="sales")
        rel.trino_catalog.get_trino_info.return_value = {
            "trino_url": "trino:443",
            "trino_catalogs": [catalog],
        }
        rel.trino_catalog.get_credentials.return_value = ("user", "pass")
        mock_list.return_value = [
            {
                "urn": "urn:existing",
                "name": "[juju] sales-ingestion",
                "type": "trino",
                "config": {"extraArgs": [{"key": "extra_env_vars", "value": json.dumps({JUJU_MANAGED_KEY: "true"})}]},
                "schedule": {"interval": "30 3 * * *", "timezone": "UTC"},
            }
        ]

        rel.reconcile_ingestions()

        mock_create.assert_not_called()
        mock_update.assert_called_once()
        mock_delete.assert_not_called()
        mock_delete_secret.assert_not_called()

    @patch("graphql.delete_secret")
    @patch("graphql.delete_ingestion_source")
    @patch("relations.trino._update_ingestion_source")
    @patch("relations.trino._create_ingestion_source")
    @patch("graphql.list_ingestion_sources")
    @patch("graphql.ensure_secret")
    @patch("graphql.list_secrets")
    def test_reconcile_never_deletes(
        self, mock_ls, _mock_es, mock_list, mock_create, mock_update, mock_delete, mock_delete_secret
    ):
        """Reconcile leaves ingestions and secrets of catalogs no longer in the relation alone."""
        rel = self._make_relation()
        rel.trino_catalog.get_trino_info.return_value = {
            "trino_url": "trino:443",
            "trino_catalogs": [],
        }
        rel.trino_catalog.get_credentials.return_value = ("user", "pass")
        secret_name = f"{TRINO_PASSWORD_SECRET_PREFIX}LEGACY"
        mock_ls.return_value = {secret_name: "urn:secret:legacy"}
        mock_list.return_value = [
            {
                "urn": "urn:old",
                "name": "[juju] legacy-ingestion",
                "type": "trino",
                "config": {"extraArgs": [{"key": "extra_env_vars", "value": json.dumps({JUJU_MANAGED_KEY: "true"})}]},
            }
        ]

        rel.reconcile_ingestions()

        mock_create.assert_not_called()
        mock_update.assert_not_called()
        mock_delete.assert_not_called()
        mock_delete_secret.assert_not_called()

    @patch("graphql.delete_secret")
    @patch("graphql.delete_ingestion_source")
    @patch("relations.trino._update_ingestion_source")
    @patch("relations.trino._create_ingestion_source")
    @patch("graphql.list_ingestion_sources")
    @patch("graphql.ensure_secret")
    @patch("graphql.list_secrets", return_value={})
    def test_reconcile_noop_when_synced(
        self, _mock_ls, _mock_es, mock_list, mock_create, mock_update, mock_delete, mock_delete_secret
    ):
        """Reconcile makes no changes when state is already in sync (no-op)."""
        rel = self._make_relation()
        rel.trino_catalog.get_trino_info.return_value = None

        rel.reconcile_ingestions()

        mock_list.assert_not_called()
        mock_create.assert_not_called()
        mock_update.assert_not_called()
        mock_delete.assert_not_called()
        mock_delete_secret.assert_not_called()

    @patch("graphql.delete_secret")
    @patch("graphql.delete_ingestion_source")
    def test_relation_broken_keeps_everything(self, mock_delete, mock_delete_secret):
        """A broken relation leaves every Juju-managed source and secret in place."""
        rel = self._make_relation()
        event = MagicMock()

        rel._on_relation_broken(event)

        mock_delete.assert_not_called()
        mock_delete_secret.assert_not_called()
        rel.charm.reconcile.assert_called_once()


class TestConnectionRefresh:
    """Tests for the create-once, refresh-connection-only update logic."""

    def _params(self, trino_url="trino:443", username="user"):
        """Build ingestion params for the given connection details."""
        default_pattern = {"allow": [".*"], "deny": []}
        return _IngestionParams(
            trino_url=trino_url,
            username=username,
            password="pass",  # nosec
            access_token="tok123",
            trino_patterns={
                "schema-pattern": default_pattern,
                "table-pattern": default_pattern,
                "view-pattern": default_pattern,
            },
        )

    def _source(self, recipe, **overrides):
        """Build an existing ingestion source dict around the given recipe."""
        source = {
            "urn": "urn:sales",
            "name": "[juju] sales-ingestion",
            "type": "trino",
            "config": {
                "recipe": json.dumps(recipe),
                "executorId": literals.DEFAULT_EXECUTOR_ID,
                "version": "",
                "debugMode": False,
                "extraArgs": [{"key": "extra_env_vars", "value": json.dumps({JUJU_MANAGED_KEY: "true"})}],
            },
            "schedule": {"interval": "15 23 * * *", "timezone": "UTC"},
        }
        source.update(overrides)
        return source

    def _operator_recipe(self):
        """Build a recipe as an operator may have customised it in the UI."""
        return {
            "source": {
                "type": "trino",
                "config": {
                    "host_port": "old-trino:443",
                    "database": "sales",
                    "username": "old-user",
                    "password": "${JUJU_MANAGED_TRINO_PASSWORD_SALES}",  # nosec B105
                    "schema_pattern": {"allow": ["finance"], "deny": []},
                    "profiling": {"enabled": True},
                    "env": "DEV",
                },
            },
            "sink": {"type": "datahub-rest", "config": {"server": "http://localhost:8080"}},
        }

    @patch("graphql.update_ingestion_source")
    def test_update_only_touches_connection_fields(self, mock_update):
        """Only host, user and password change; every operator edit is preserved."""
        source = self._source(self._operator_recipe())

        with patch.dict(os.environ, NO_PROXY_ENV, clear=True):
            assert _update_ingestion_source("tok", "urn:sales", source, self._params()) is True

        _, urn, input_data = mock_update.call_args[0]
        assert urn == "urn:sales"
        config = json.loads(input_data["config"]["recipe"])["source"]["config"]
        assert config["host_port"] == "trino:443"
        assert config["username"] == "user"
        assert config["password"] == "${JUJU_MANAGED_TRINO_PASSWORD_SALES}"
        # Operator customisations survive untouched.
        assert config["schema_pattern"] == {"allow": ["finance"], "deny": []}
        assert config["profiling"] == {"enabled": True}
        assert config["env"] == "DEV"
        assert json.loads(input_data["config"]["recipe"])["sink"]["config"] == {"server": "http://localhost:8080"}

    @patch("graphql.update_ingestion_source")
    def test_update_preserves_source_definition(self, mock_update):
        """Name, schedule, executor, version, debug mode and extra args are echoed back."""
        source = self._source(self._operator_recipe())
        source["schedule"] = {"interval": "15 23 * * *", "timezone": "Europe/Rome"}
        source["config"]["executorId"] = "custom-executor"
        source["config"]["version"] = "0.14.1"
        source["config"]["debugMode"] = True
        source["config"]["extraArgs"].append({"key": "operator_arg", "value": "keep"})

        with patch.dict(os.environ, NO_PROXY_ENV, clear=True):
            _update_ingestion_source("tok", "urn:sales", source, self._params())

        input_data = mock_update.call_args[0][2]
        assert input_data["name"] == "[juju] sales-ingestion"
        assert input_data["type"] == "trino"
        assert input_data["schedule"] == {"interval": "15 23 * * *", "timezone": "Europe/Rome"}
        assert input_data["config"]["executorId"] == "custom-executor"
        assert input_data["config"]["version"] == "0.14.1"
        assert input_data["config"]["debugMode"] is True
        assert {"key": "operator_arg", "value": "keep"} in input_data["config"]["extraArgs"]

    @patch("graphql.update_ingestion_source")
    def test_update_skipped_when_connection_unchanged(self, mock_update):
        """No mutation is sent when the connection details are already current."""
        recipe = self._operator_recipe()
        recipe["source"]["config"]["host_port"] = "trino:443"
        recipe["source"]["config"]["username"] = "user"

        with patch.dict(os.environ, NO_PROXY_ENV, clear=True):
            assert _update_ingestion_source("tok", "urn:sales", self._source(recipe), self._params()) is False

        mock_update.assert_not_called()

    @patch("graphql.update_ingestion_source")
    def test_update_drops_password_over_http(self, mock_update):
        """The password reference is removed when the connection is not HTTPS."""
        source = self._source(self._operator_recipe())

        with patch.dict(os.environ, NO_PROXY_ENV, clear=True):
            _update_ingestion_source("tok", "urn:sales", source, self._params(trino_url="trino:8080"))

        config = json.loads(mock_update.call_args[0][2]["config"]["recipe"])["source"]["config"]
        assert "password" not in config
        assert config["host_port"] == "trino:8080"

    @patch("graphql.update_ingestion_source")
    def test_update_patches_yaml_recipe_saved_by_the_ui(self, mock_update):
        """A recipe the operator saved through the DataHub UI is YAML, not JSON."""
        ui_recipe = (
            "source:\n"
            "    type: trino\n"
            "    config:\n"
            "        host_port: 'old-trino:443'\n"
            "        database: sales\n"
            "        username: old-user\n"
            "        password: '${JUJU_MANAGED_TRINO_PASSWORD_SALES}'\n"
            "        schema_pattern:\n"
            "            allow:\n"
            "                - finance\n"
            "sink:\n"
            "    type: datahub-rest\n"
            "    config:\n"
            "        server: 'http://localhost:8080'\n"
        )
        source = self._source({})
        source["config"]["recipe"] = ui_recipe

        with patch.dict(os.environ, NO_PROXY_ENV, clear=True):
            assert _update_ingestion_source("tok", "urn:sales", source, self._params()) is True

        sent = mock_update.call_args[0][2]["config"]["recipe"]
        # Written back as YAML, the language it arrived in.
        with pytest.raises(json.JSONDecodeError):
            json.loads(sent)
        config = yaml.safe_load(sent)["source"]["config"]
        assert config["host_port"] == "trino:443"
        assert config["username"] == "user"
        assert config["password"] == "${JUJU_MANAGED_TRINO_PASSWORD_SALES}"
        assert config["schema_pattern"] == {"allow": ["finance"]}
        assert yaml.safe_load(sent)["sink"]["config"]["server"] == "http://localhost:8080"

    @patch("graphql.update_ingestion_source")
    def test_update_keeps_json_recipe_as_json(self, mock_update):
        """A charm-created recipe stays JSON rather than being rewritten as YAML."""
        source = self._source(self._operator_recipe())

        with patch.dict(os.environ, NO_PROXY_ENV, clear=True):
            _update_ingestion_source("tok", "urn:sales", source, self._params())

        sent = mock_update.call_args[0][2]["config"]["recipe"]
        assert json.loads(sent)["source"]["config"]["host_port"] == "trino:443"

    @patch("graphql.update_ingestion_source")
    def test_update_skips_yaml_recipe_already_current(self, mock_update):
        """A YAML recipe with current connection details sends no mutation."""
        ui_recipe = "source:\n  type: trino\n  config:\n    host_port: trino:443\n    username: user\n    password: '${JUJU_MANAGED_TRINO_PASSWORD_SALES}'\n"
        source = self._source({})
        source["config"]["recipe"] = ui_recipe

        with patch.dict(os.environ, NO_PROXY_ENV, clear=True):
            assert _update_ingestion_source("tok", "urn:sales", source, self._params()) is False

        mock_update.assert_not_called()

    @patch("graphql.update_ingestion_source")
    def test_update_skips_unparseable_recipe(self, mock_update):
        """A recipe the charm cannot parse is left untouched rather than overwritten."""
        source = self._source(self._operator_recipe())
        # A scalar, not a mapping: parses as YAML but is not a usable recipe.
        source["config"]["recipe"] = "not-a-recipe"

        with patch.dict(os.environ, NO_PROXY_ENV, clear=True):
            assert _update_ingestion_source("tok", "urn:sales", source, self._params()) is False

        mock_update.assert_not_called()

    @patch("graphql.update_ingestion_source")
    def test_update_sets_proxy_vars_and_keeps_operator_env(self, mock_update):
        """Model proxy config lands in extra_env_vars without dropping operator vars."""
        source = self._source(self._operator_recipe())
        source["config"]["extraArgs"] = [
            {
                "key": "extra_env_vars",
                "value": json.dumps({JUJU_MANAGED_KEY: "true", "OPERATOR_VAR": "keep"}),
            }
        ]

        with patch.dict(os.environ, PROXY_ENV, clear=True):
            _update_ingestion_source("tok", "urn:sales", source, self._params())

        env = json.loads(mock_update.call_args[0][2]["config"]["extraArgs"][0]["value"])
        assert env["HTTP_PROXY"] == "http://proxy:8080"
        assert env["https_proxy"] == "http://proxy:8443"
        assert env["OPERATOR_VAR"] == "keep"
        assert env[JUJU_MANAGED_KEY] == "true"

    @patch("graphql.update_ingestion_source")
    def test_update_removes_proxy_vars_dropped_from_model_config(self, mock_update):
        """Proxy variables no longer in the model config are removed from the source."""
        source = self._source(self._operator_recipe())
        source["config"]["extraArgs"] = [
            {
                "key": "extra_env_vars",
                "value": json.dumps(
                    {
                        JUJU_MANAGED_KEY: "true",
                        "HTTP_PROXY": "http://old:8080",
                        "http_proxy": "http://old:8080",
                        "OPERATOR_VAR": "keep",
                    }
                ),
            }
        ]

        with patch.dict(os.environ, NO_PROXY_ENV, clear=True):
            _update_ingestion_source("tok", "urn:sales", source, self._params())

        env = json.loads(mock_update.call_args[0][2]["config"]["extraArgs"][0]["value"])
        assert env == {JUJU_MANAGED_KEY: "true", "OPERATOR_VAR": "keep"}

    @patch("graphql.update_ingestion_source")
    def test_proxy_change_alone_triggers_update(self, mock_update):
        """A proxy change is enough to update a source whose connection is current."""
        recipe = self._operator_recipe()
        recipe["source"]["config"]["host_port"] = "trino:443"
        recipe["source"]["config"]["username"] = "user"
        source = self._source(recipe)

        with patch.dict(os.environ, PROXY_ENV, clear=True):
            assert _update_ingestion_source("tok", "urn:sales", source, self._params()) is True

        env = json.loads(mock_update.call_args[0][2]["config"]["extraArgs"][0]["value"])
        assert env["HTTPS_PROXY"] == "http://proxy:8443"

    @patch("graphql.update_ingestion_source")
    def test_update_skipped_when_proxy_already_current(self, mock_update):
        """No mutation is sent when both connection and proxy variables are current."""
        recipe = self._operator_recipe()
        recipe["source"]["config"]["host_port"] = "trino:443"
        recipe["source"]["config"]["username"] = "user"
        source = self._source(recipe)
        with patch.dict(os.environ, PROXY_ENV, clear=True):
            source["config"]["extraArgs"] = _build_managed_extra_args()

            assert _update_ingestion_source("tok", "urn:sales", source, self._params()) is False

        mock_update.assert_not_called()

    @patch("graphql.update_ingestion_source")
    def test_update_skips_recipe_without_source_config(self, mock_update):
        """A recipe with no source config is left untouched rather than rebuilt."""
        source = self._source({"sink": {"type": "datahub-rest"}})

        with patch.dict(os.environ, NO_PROXY_ENV, clear=True):
            assert _update_ingestion_source("tok", "urn:sales", source, self._params()) is False

        mock_update.assert_not_called()


class TestScheduleStability:  # pylint: disable=too-many-positional-arguments
    """Tests for schedule-once policy."""

    @patch("graphql.delete_secret")
    @patch("graphql.delete_ingestion_source")
    @patch("relations.trino._update_ingestion_source")
    @patch("relations.trino._create_ingestion_source")
    @patch("graphql.list_ingestion_sources")
    @patch("graphql.ensure_secret")
    @patch("graphql.list_secrets", return_value={})
    def test_update_preserves_existing_schedule(
        self, _mock_ls, _mock_es, mock_list, mock_create, mock_update, mock_delete, _mock_delete_secret
    ):
        """Update reconciliation preserves the original schedule."""
        rel = TestReconciliation()._make_relation()
        catalog = SimpleNamespace(name="marketing")
        rel.trino_catalog.get_trino_info.return_value = {
            "trino_url": "trino:443",
            "trino_catalogs": [catalog],
        }
        rel.trino_catalog.get_credentials.return_value = ("user", "pass")
        original_schedule = {"interval": "15 23 * * *", "timezone": "UTC"}
        mock_list.return_value = [
            {
                "urn": "urn:marketing",
                "name": "[juju] marketing-ingestion",
                "type": "trino",
                "config": {
                    "extraArgs": [{"key": "extra_env_vars", "value": json.dumps({JUJU_MANAGED_KEY: "true"})}],
                    "executorId": literals.DEFAULT_EXECUTOR_ID,
                },
                "schedule": original_schedule,
            }
        ]

        rel.reconcile_ingestions()

        call_args = mock_update.call_args
        passed_source = call_args[0][2]
        assert passed_source["schedule"] == original_schedule


class TestAuthRetry:  # pylint: disable=too-many-positional-arguments
    """Tests for authentication error handling and token refresh."""

    def _make_relation(self):
        """Create TrinoRelation wired for auth retry tests."""
        return TestReconciliation()._make_relation()

    @patch("graphql.delete_secret")
    @patch("graphql.delete_ingestion_source")
    @patch("relations.trino._update_ingestion_source")
    @patch("relations.trino._create_ingestion_source")
    @patch("graphql.list_ingestion_sources")
    @patch("graphql.ensure_secret")
    @patch("graphql.list_secrets")
    def test_reconcile_retries_on_auth_error(
        self, mock_ls, _mock_es, mock_list, mock_create, _mock_update, _mock_delete, _mock_delete_secret
    ):
        """Reconcile creates a fresh token, persists it, and retries on auth failure."""
        rel = self._make_relation()
        catalog = SimpleNamespace(name="sales")
        rel.trino_catalog.get_trino_info.return_value = {
            "trino_url": "trino:443",
            "trino_catalogs": [catalog],
        }
        rel.trino_catalog.get_credentials.return_value = ("user", "pass")
        mock_ls.side_effect = [AuthenticationError("expired"), {}]
        mock_list.return_value = []
        mock_create.return_value = "urn:new"

        with (
            patch("graphql.create_access_token", return_value="new-tok"),
            patch.object(rel, "_store_access_token") as mock_store,
        ):
            rel.reconcile_ingestions()

        assert mock_ls.call_count == 2
        mock_create.assert_called_once()
        mock_store.assert_called_once_with("new-tok")
