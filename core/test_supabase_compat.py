import json
import uuid

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings


class SupabaseCompatTests(TestCase):
    """Testes dos endpoints /auth/v1/* e /rest/v1/* usados pelo EVChargeLog_ALL."""

    @classmethod
    def setUpTestData(cls):
        # Em SQLite (ambiente de testes unitários), cria as tabelas/colunas extras do app AAOS
        if connection.vendor == "sqlite":
            with connection.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS core_vehicle (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER,
                        owner_id TEXT NOT NULL,
                        nome TEXT NOT NULL,
                        marca TEXT,
                        modelo TEXT NOT NULL,
                        ano INTEGER,
                        placa TEXT,
                        vin TEXT,
                        tipo_conector TEXT,
                        capacidade_bateria_kwh REAL,
                        potencia_max_ac_kw REAL,
                        potencia_max_dc_kw REAL,
                        is_default INTEGER DEFAULT 0,
                        fabrica_montagem TEXT
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS core_charge_location (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        owner_id TEXT NOT NULL,
                        nome TEXT NOT NULL,
                        latitude REAL NOT NULL,
                        longitude REAL NOT NULL,
                        endereco TEXT
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS core_vehicle_ownership (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        vin TEXT NOT NULL,
                        owner_id TEXT NOT NULL,
                        started_at TEXT NOT NULL,
                        ended_at TEXT,
                        UNIQUE(vin, owner_id, started_at)
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS core_recharge_raw (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        vehicle_id INTEGER,
                        user_id INTEGER,
                        owner_id TEXT NOT NULL,
                        session_uuid TEXT UNIQUE,
                        session_start_timestamp TEXT NOT NULL,
                        session_end_timestamp TEXT,
                        duracao_segundos INTEGER DEFAULT 0,
                        soc_inicial INTEGER NOT NULL,
                        soc_final INTEGER,
                        bms_energia_kwh REAL NOT NULL,
                        potencia_pico_kw REAL,
                        temperatura_media_c REAL,
                        is_ac INTEGER DEFAULT 1,
                        latitude REAL,
                        longitude REAL,
                        odometro_km REAL,
                        status TEXT DEFAULT 'DETECTED',
                        processed_recharge_id INTEGER
                    );
                    """
                )
                # Adiciona owner_id/vehicle_id às tabelas Django em SQLite, se ausentes
                existing_rc = {c.name for c in connection.introspection.get_table_description(cur, "core_recharge")}
                if "owner_id" not in existing_rc:
                    cur.execute("ALTER TABLE core_recharge ADD COLUMN owner_id TEXT;")
                if "vehicle_id" not in existing_rc:
                    cur.execute("ALTER TABLE core_recharge ADD COLUMN vehicle_id INTEGER;")
                if "potencia_pico_kw" not in existing_rc:
                    cur.execute("ALTER TABLE core_recharge ADD COLUMN potencia_pico_kw REAL;")

                existing_st = {c.name for c in connection.introspection.get_table_description(cur, "core_settings")}
                if "owner_id" not in existing_st:
                    cur.execute("ALTER TABLE core_settings ADD COLUMN owner_id TEXT;")
                if "vehicle_id" not in existing_st:
                    cur.execute("ALTER TABLE core_settings ADD COLUMN vehicle_id INTEGER;")
                cur.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_core_settings_owner_vehicle ON core_settings (owner_id, vehicle_id);"
                )

    def setUp(self):
        User = get_user_model()
        self.user_a = User.objects.create_user(
            username="alice", email="alice@example.com", password="Password123!"
        )
        self.user_b = User.objects.create_user(
            username="bob", email="bob@example.com", password="Password456!"
        )

    def _login(self, email: str, password: str, apikey: str = "test-anon-key") -> dict:
        res = self.client.post(
            "/auth/v1/token?grant_type=password",
            data=json.dumps({"email": email, "password": password}),
            content_type="application/json",
            HTTP_APIKEY=apikey,
        )
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    @override_settings(COMPAT_ANON_KEY="test-anon-key")
    def test_auth_login_refresh_logout_and_apikey(self):
        # Sem apikey -> 401
        bad = self.client.post(
            "/auth/v1/token?grant_type=password",
            data=json.dumps({"email": "alice@example.com", "password": "Password123!"}),
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 401)

        # Login válido
        sess = self._login("alice@example.com", "Password123!")
        self.assertIn("access_token", sess)
        self.assertIn("refresh_token", sess)
        self.assertEqual(sess["user"]["email"], "alice@example.com")
        uuid.UUID(sess["user"]["id"])  # UUID válido

        # Refresh token gera novo access_token
        ref = self.client.post(
            "/auth/v1/token?grant_type=refresh_token",
            data=json.dumps({"refresh_token": sess["refresh_token"]}),
            content_type="application/json",
            HTTP_APIKEY="test-anon-key",
        )
        self.assertEqual(ref.status_code, 200)
        self.assertIn("access_token", ref.json())

        # Logout revoga tokens anteriores
        out = self.client.post(
            "/auth/v1/logout",
            data="{}",
            content_type="application/json",
            HTTP_APIKEY="test-anon-key",
            HTTP_AUTHORIZATION=f"Bearer {sess['access_token']}",
        )
        self.assertEqual(out.status_code, 204)

        # Token antigo deixa de funcionar
        after = self.client.get(
            "/rest/v1/core_vehicle?select=*",
            HTTP_APIKEY="test-anon-key",
            HTTP_AUTHORIZATION=f"Bearer {sess['access_token']}",
        )
        self.assertEqual(after.status_code, 401)

    @override_settings(COMPAT_ANON_KEY="test-anon-key")
    def test_signup_and_duplicate_rejection(self):
        res = self.client.post(
            "/auth/v1/signup",
            data=json.dumps({"email": "novo@example.com", "password": "Password789!"}),
            content_type="application/json",
            HTTP_APIKEY="test-anon-key",
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["user"]["email"], "novo@example.com")

        dup = self.client.post(
            "/auth/v1/signup",
            data=json.dumps({"email": "novo@example.com", "password": "Password789!"}),
            content_type="application/json",
            HTTP_APIKEY="test-anon-key",
        )
        self.assertEqual(dup.status_code, 422)

    @override_settings(COMPAT_ANON_KEY="test-anon-key")
    def test_rest_crud_upsert_and_cross_user_isolation(self):
        sess_a = self._login("alice@example.com", "Password123!")
        sess_b = self._login("bob@example.com", "Password456!")
        hdr_a = {
            "HTTP_APIKEY": "test-anon-key",
            "HTTP_AUTHORIZATION": f"Bearer {sess_a['access_token']}",
        }
        hdr_b = {
            "HTTP_APIKEY": "test-anon-key",
            "HTTP_AUTHORIZATION": f"Bearer {sess_b['access_token']}",
        }

        # 1. Tabela não permitida -> 404
        res_404 = self.client.get("/rest/v1/auth_user?select=*", **hdr_a)
        self.assertEqual(res_404.status_code, 404)

        # 2. Alice cria veículo
        v_res = self.client.post(
            "/rest/v1/core_vehicle",
            data=json.dumps({"nome": "Volvo EX30", "marca": "Volvo", "modelo": "EX30", "vin": "YV1TEST0000000001"}),
            content_type="application/json",
            HTTP_PREFER="return=representation",
            **hdr_a,
        )
        self.assertEqual(v_res.status_code, 201, v_res.content)
        vehicle_id = v_res.json()[0]["id"]
        self.assertEqual(v_res.json()[0]["owner_id"], sess_a["user"]["id"])

        # 3. Alice cria recarga e atualiza via upsert on_conflict=id
        r_res = self.client.post(
            "/rest/v1/core_recharge",
            data=json.dumps({
                "data": "2026-12-20T12:00:00.000Z",
                "kwh": 25.5,
                "custo": 40.0,
                "isento": False,
                "odometro": 12000.0,
                "bateria_antes": 30,
                "bateria_depois": 80,
                "tipo_recarga": "DC",
                "local": "Eletroposto Teste",
                "vehicle_id": vehicle_id,
                "potencia_pico_kw": 115.2,
            }),
            content_type="application/json",
            HTTP_PREFER="return=representation",
            **hdr_a,
        )
        self.assertEqual(r_res.status_code, 201, r_res.content)
        rec_id = r_res.json()[0]["id"]
        self.assertEqual(r_res.json()[0]["user_id"], self.user_a.id)

        r_upd = self.client.post(
            "/rest/v1/core_recharge?on_conflict=id",
            data=json.dumps({
                "id": rec_id,
                "data": "2026-12-20T12:00:00.000Z",
                "kwh": 26.0,
                "custo": 42.0,
                "isento": False,
                "odometro": 12000.0,
                "bateria_antes": 30,
                "bateria_depois": 82,
                "tipo_recarga": "DC",
                "local": "Eletroposto Atualizado",
                "vehicle_id": vehicle_id,
            }),
            content_type="application/json",
            HTTP_PREFER="resolution=merge-duplicates,return=representation",
            **hdr_a,
        )
        self.assertEqual(r_upd.status_code, 201, r_upd.content)
        self.assertEqual(r_upd.json()[0]["local"], "Eletroposto Atualizado")

        # 4. Bob NÃO vê, NÃO sobrescreve e NÃO apaga dados de Alice
        bob_list = self.client.get("/rest/v1/core_recharge?select=*&order=id.desc", **hdr_b)
        self.assertEqual(bob_list.status_code, 200)
        self.assertEqual(bob_list.json(), [])

        bob_hijack = self.client.post(
            "/rest/v1/core_recharge?on_conflict=id",
            data=json.dumps({
                "id": rec_id,
                "data": "2026-12-20T12:00:00.000Z",
                "kwh": 999.0,
                "custo": 0.0,
                "isento": True,
                "odometro": 1.0,
                "bateria_antes": 10,
                "bateria_depois": 90,
                "tipo_recarga": "AC",
                "local": "Hackeado",
            }),
            content_type="application/json",
            HTTP_PREFER="resolution=merge-duplicates,return=representation",
            **hdr_b,
        )
        self.assertEqual(bob_hijack.status_code, 403)

        self.client.delete(f"/rest/v1/core_recharge?id=eq.{rec_id}", **hdr_b)
        alice_list = self.client.get("/rest/v1/core_recharge?select=*&order=id.desc", **hdr_a)
        self.assertEqual(len(alice_list.json()), 1)
        self.assertEqual(alice_list.json()[0]["local"], "Eletroposto Atualizado")

        # 5. Ownership upsert sem campos extras (conflito no-op retorna a linha!)
        own_payload = {
            "vin": "YV1TEST0000000001",
            "owner_id": sess_a["user"]["id"],
            "started_at": "2026-01-01T00:00:00.000Z",
        }
        for _ in range(2):
            own_res = self.client.post(
                "/rest/v1/core_vehicle_ownership?on_conflict=vin,owner_id,started_at",
                data=json.dumps(own_payload),
                content_type="application/json",
                HTTP_PREFER="resolution=merge-duplicates,return=representation",
                **hdr_a,
            )
            self.assertEqual(own_res.status_code, 201, own_res.content)
            self.assertEqual(own_res.json()[0]["vin"], "YV1TEST0000000001")

        # 6. Settings upsert on_conflict=owner_id,vehicle_id + Raw session upsert on_conflict=session_uuid
        st_res = self.client.post(
            "/rest/v1/core_settings?on_conflict=owner_id,vehicle_id",
            data=json.dumps({"vehicle_id": vehicle_id, "preco_gasolina": 6.29, "consumo_km_l": 11.5, "preco_kwh_medio": 1.1}),
            content_type="application/json",
            HTTP_PREFER="resolution=merge-duplicates,return=representation",
            **hdr_a,
        )
        self.assertEqual(st_res.status_code, 201, st_res.content)

        raw_uuid = str(uuid.uuid4())
        raw_res = self.client.post(
            "/rest/v1/core_recharge_raw?on_conflict=session_uuid",
            data=json.dumps({
                "session_uuid": raw_uuid,
                "vehicle_id": vehicle_id,
                "session_start_timestamp": "2026-12-20T12:00:00.000Z",
                "soc_inicial": 30,
                "bms_energia_kwh": 25.0,
                "status": "COMPLETED",
            }),
            content_type="application/json",
            HTTP_PREFER="resolution=merge-duplicates,return=representation",
            **hdr_a,
        )
        self.assertEqual(raw_res.status_code, 201, raw_res.content)
        self.assertEqual(raw_res.json()[0]["session_uuid"], raw_uuid)

        # 7. Alice apaga a própria recarga
        del_res = self.client.delete(f"/rest/v1/core_recharge?id=eq.{rec_id}", **hdr_a)
        self.assertEqual(del_res.status_code, 204)
        self.assertEqual(self.client.get("/rest/v1/core_recharge?select=*", **hdr_a).json(), [])
