"""Tests complets pour le serveur MCP lecture seule (/mcp — Streamable HTTP)."""
import json
from datetime import date, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import (
    Account,
    AccountType,
    Category,
    CategoryType,
    Goal,
    Project,
    ProjectItem,
    ProjectStatus,
    Transaction,
    TransactionState,
    TransactionType,
)


MCP_TEST_TOKEN = "mimo_mcp_test_secret_token_0123456789abcdef"


def _rpc(method: str, params: dict | None = None, req_id: int | None = 1) -> dict:
    payload: dict = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        payload["id"] = req_id
    if params is not None:
        payload["params"] = params
    return payload


@pytest.mark.asyncio
class TestMcpReadOnlyServer:
    """Vérifie auth Bearer, protocole MCP Streamable HTTP, les 4 outils, confidentialité et lecture seule."""

    async def test_mcp_auth_fail_closed_and_bearer_validation(
        self,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ):
        # 1. Sans MCP_API_TOKEN configuré -> 503 (fail-closed)
        monkeypatch.setattr(settings, "MCP_API_TOKEN", "")
        res_unconfigured = await client.post("/mcp", json=_rpc("ping"))
        assert res_unconfigured.status_code == 503

        # 2. Avec MCP_API_TOKEN configuré -> sans header ou mauvais token = 401
        monkeypatch.setattr(settings, "MCP_API_TOKEN", MCP_TEST_TOKEN)
        res_no_header = await client.post("/mcp", json=_rpc("ping"))
        assert res_no_header.status_code == 401

        res_bad_token = await client.post(
            "/mcp",
            json=_rpc("ping"),
            headers={"Authorization": "Bearer wrong_token"},
        )
        assert res_bad_token.status_code == 401

        # 3. Avec le bon Bearer token -> 200 OK
        res_ok = await client.post(
            "/mcp",
            json=_rpc("ping"),
            headers={"Authorization": f"Bearer {MCP_TEST_TOKEN}"},
        )
        assert res_ok.status_code == 200
        assert res_ok.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}

    async def test_mcp_handshake_and_tools_list_are_readonly(
        self,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(settings, "MCP_API_TOKEN", MCP_TEST_TOKEN)
        headers = {"Authorization": f"Bearer {MCP_TEST_TOKEN}"}

        init_res = await client.post(
            "/mcp",
            json=_rpc(
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "meta-muse", "version": "1.0"},
                },
            ),
            headers=headers,
        )
        assert init_res.status_code == 200
        init_data = init_res.json()["result"]
        assert init_data["protocolVersion"] == "2025-03-26"
        assert init_data["serverInfo"]["name"] == "mimo-finance-mcp"

        # Notification initialized (pas d'id) -> 202 Accepted
        notif_res = await client.post(
            "/mcp",
            json=_rpc("notifications/initialized", req_id=None),
            headers=headers,
        )
        assert notif_res.status_code == 202

        # tools/list -> 4 outils strictement readOnlyHint=True
        list_res = await client.post("/mcp", json=_rpc("tools/list"), headers=headers)
        assert list_res.status_code == 200
        tools = list_res.json()["result"]["tools"]
        names = {t["name"] for t in tools}
        assert names == {
            "resume_finances",
            "depenses_par_categorie",
            "projection",
            "simuler_achat",
        }
        for tool in tools:
            assert tool["annotations"]["readOnlyHint"] is True
            assert tool["annotations"]["destructiveHint"] is False

        # GET /mcp -> 405, DELETE /mcp -> 204
        assert (await client.get("/mcp", headers=headers)).status_code == 405
        assert (await client.delete("/mcp", headers=headers)).status_code == 204

    async def test_mcp_four_tools_accuracy_privacy_and_zero_writes(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user,
        monkeypatch: pytest.MonkeyPatch,
    ):
        household_id = test_user.household_id
        monkeypatch.setattr(settings, "MCP_API_TOKEN", MCP_TEST_TOKEN)
        monkeypatch.setattr(settings, "MCP_USER_EMAIL", test_user.email)
        monkeypatch.setattr(settings, "MCP_HOUSEHOLD_ID", None)
        headers = {"Authorization": f"Bearer {MCP_TEST_TOKEN}"}

        today = date.today()

        # Données réalistes avec informations sensibles (IBAN + libellé bancaire brut) qui ne doivent JAMAIS fuiter
        checking = Account(
            household_id=household_id,
            name="SG Courant",
            type=AccountType.CHECKING,
            initial_balance=Decimal("2500.00"),
            iban_masked="FR76 •••• 9988",
            external_account_id="secret-ext-acc-12345",
        )
        savings = Account(
            household_id=household_id,
            name="Livret A",
            type=AccountType.SAVINGS,
            initial_balance=Decimal("4000.00"),
        )
        db_session.add_all([checking, savings])
        await db_session.flush()

        cat_courses = Category(
            household_id=household_id,
            name="Courses",
            type=CategoryType.EXPENSE,
            color="#10b981",
        )
        cat_salaire = Category(
            household_id=household_id,
            name="Salaire",
            type=CategoryType.INCOME,
            color="#3b82f6",
        )
        db_session.add_all([cat_courses, cat_salaire])
        await db_session.flush()

        secret_bank_label = "CB CARREFOUR MARKET 4970****1234 PARIS 15E"
        tx_income = Transaction(
            household_id=household_id,
            account_id=checking.id,
            category_id=cat_salaire.id,
            description="VIR EMPLOYEUR SECRET SAS",
            amount=Decimal("2800.00"),
            transaction_date=today - timedelta(days=5),
            type=TransactionType.INCOME,
            state=TransactionState.REALIZED,
        )
        tx_expense = Transaction(
            household_id=household_id,
            account_id=checking.id,
            category_id=cat_courses.id,
            description=secret_bank_label,
            amount=Decimal("-300.00"),
            transaction_date=today - timedelta(days=2),
            type=TransactionType.EXPENSE,
            state=TransactionState.REALIZED,
        )
        tx_future_bill = Transaction(
            household_id=household_id,
            account_id=checking.id,
            category_id=cat_courses.id,
            description="Loyer futur",
            amount=Decimal("-800.00"),
            transaction_date=today + timedelta(days=10),
            type=TransactionType.EXPENSE,
            state=TransactionState.PROJECTED,
        )
        db_session.add_all([tx_income, tx_expense, tx_future_bill])

        project = Project(
            household_id=household_id,
            created_by=test_user.id,
            name="Voyage Tokyo",
            status=ProjectStatus.DRAFT,
            total_budget=Decimal("3000.00"),
        )
        db_session.add(project)
        await db_session.flush()
        db_session.add(
            ProjectItem(
                project_id=project.id,
                name="Billets d'avion",
                amount=Decimal("1200.00"),
                planned_date=today + timedelta(days=60),
                account_id=checking.id,
            )
        )

        goal = Goal(
            household_id=None,
            user_id=test_user.id,
            created_by=test_user.id,
            name="Matelas de sécurité",
            target_amount=Decimal("5000.00"),
            current_amount=Decimal("2500.00"),
        )
        db_session.add(goal)
        await db_session.commit()

        # Compter transactions & objectifs AVANT les appels MCP pour vérifier 0 écriture
        tx_count_before = (
            await db_session.execute(
                select(func.count(Transaction.id)).where(
                    Transaction.household_id == household_id
                )
            )
        ).scalar_one()
        goal_count_before = (
            await db_session.execute(
                select(func.count(Goal.id)).where(
                    Goal.user_id == test_user.id
                )
            )
        ).scalar_one()

        # --- 1. resume_finances ---
        r1 = await client.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "resume_finances", "arguments": {}}, req_id=10),
            headers=headers,
        )
        assert r1.status_code == 200
        res1 = r1.json()["result"]
        assert res1["isError"] is False
        raw_text1 = res1["content"][0]["text"]
        data1 = json.loads(raw_text1)

        # Solde total = 2500 + 2800 - 300 (courant = 5000) + 4000 (épargne) = 9000
        assert data1["patrimoine_total_eur"] == pytest.approx(9000.0)
        assert data1["tresorerie_disponible_eur"] == pytest.approx(5000.0)
        assert data1["epargne_et_placements_eur"] == pytest.approx(4000.0)
        assert any(p["nom"] == "Voyage Tokyo" for p in data1["projets_actifs"])
        assert any(g["nom"] == "Matelas de sécurité" for g in data1["objectifs_actifs"])
        # Confidentialité stricte : aucun IBAN, aucun external_account_id, aucun libellé bancaire brut
        assert "FR76" not in raw_text1
        assert "9988" not in raw_text1
        assert "secret-ext-acc" not in raw_text1
        assert secret_bank_label not in raw_text1
        assert test_user.email not in raw_text1

        # --- 2. depenses_par_categorie ---
        r2 = await client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {"name": "depenses_par_categorie", "arguments": {"months": 3}},
                req_id=11,
            ),
            headers=headers,
        )
        assert r2.status_code == 200
        res2 = r2.json()["result"]
        assert res2["isError"] is False
        raw_text2 = res2["content"][0]["text"]
        data2 = json.loads(raw_text2)
        assert any(
            c["categorie"] == "Courses" and c["total_periode_eur"] == pytest.approx(300.0)
            for c in data2["totaux_depenses_par_categorie"]
        )
        assert any(
            c["categorie"] == "Salaire" and c["total_periode_eur"] == pytest.approx(2800.0)
            for c in data2["totaux_revenus_par_categorie"]
        )
        # Jamais de libellé bancaire individuel !
        assert secret_bank_label not in raw_text2
        assert "VIR EMPLOYEUR" not in raw_text2

        # --- 3. projection ---
        r3 = await client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {"name": "projection", "arguments": {"months": 3, "exclude_future_income": True}},
                req_id=12,
            ),
            headers=headers,
        )
        assert r3.status_code == 200
        res3 = r3.json()["result"]
        assert res3["isError"] is False
        data3 = json.loads(res3["content"][0]["text"])
        assert data3["synthese"]["nombre_mois"] == 3
        assert data3["options"]["sans_revenus_futurs"] is True
        assert len(data3["mois"]) == 3

        # --- 4. simuler_achat (strictement lecture seule !) ---
        r4 = await client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {
                    "name": "simuler_achat",
                    "arguments": {
                        "nom": "Vélo électrique",
                        "montant": 1800,
                        "mode_paiement": "INSTALLMENTS",
                        "nombre_mensualites": 3,
                        "date_debut": (today + timedelta(days=5)).isoformat(),
                    },
                },
                req_id=13,
            ),
            headers=headers,
        )
        assert r4.status_code == 200
        res4 = r4.json()["result"]
        assert res4["isError"] is False
        data4 = json.loads(res4["content"][0]["text"])
        assert data4["simulation"]["cout_total_eur"] == pytest.approx(1800.0)
        assert data4["verdict"]["statut"] in ("SUCCESS", "WARNING", "DANGER")
        assert len(data4["comparaison_mensuelle"]) == 12

        # Vérifier qu'AUCUNE écriture n'a été faite en base
        tx_count_after = (
            await db_session.execute(
                select(func.count(Transaction.id)).where(
                    Transaction.household_id == household_id
                )
            )
        ).scalar_one()
        goal_count_after = (
            await db_session.execute(
                select(func.count(Goal.id)).where(
                    Goal.user_id == test_user.id
                )
            )
        ).scalar_one()
        assert tx_count_after == tx_count_before
        assert goal_count_after == goal_count_before
