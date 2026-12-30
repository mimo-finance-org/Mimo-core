"""
Read-Only Financial MCP Service (Meta Muse / Claude / MCP clients).

Strictly read-only aggregation & simulation layer that reuses Mimo's exact
backend engines (AccountService, ProjectionService, ProjectService, GoalService)
while stripping sensitive PII (no IBANs, no account numbers, no raw bank labels,
no user emails).
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from dateutil.relativedelta import relativedelta
from sqlalchemy import and_, extract, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.account import AccountType
from app.models.category import Category
from app.models.recurring_template import Frequency, RecurringTemplate
from app.models.transaction import Transaction, TransactionState, TransactionType
from app.models.user import User
from app.services.account_service import AccountService
from app.services.goal_service import GoalService
from app.services.project_service import ProjectService
from app.services.projection_service import ProjectionService


ACCOUNT_TYPE_LABELS: Dict[str, str] = {
    AccountType.CHECKING.value: "Comptes courants",
    AccountType.SAVINGS.value: "Épargne & livrets",
    AccountType.INVESTMENT.value: "Placements & investissements",
    AccountType.CASH.value: "Espèces",
    AccountType.LOAN.value: "Crédits & prêts",
    AccountType.OTHER.value: "Autres comptes",
}


def _to_monthly_factor(freq: Frequency, custom_days: Optional[int] = None) -> Decimal:
    if freq == Frequency.WEEKLY:
        return Decimal("52") / Decimal("12")
    if freq == Frequency.MONTHLY:
        return Decimal("1")
    if freq == Frequency.QUARTERLY:
        return Decimal("1") / Decimal("3")
    if freq == Frequency.YEARLY:
        return Decimal("1") / Decimal("12")
    if freq == Frequency.CUSTOM and custom_days and custom_days > 0:
        return Decimal("30.4375") / Decimal(str(custom_days))
    return Decimal("1")


class McpReadOnlyService:
    """Strictly read-only data & simulation service backing /mcp tools."""

    @staticmethod
    async def resolve_target_context(
        db: AsyncSession,
    ) -> Tuple[str, Optional[str]]:
        """
        Resolve (household_id, user_id) configured for the MCP read-only endpoint.
        Raises ValueError if neither MCP_HOUSEHOLD_ID nor MCP_USER_EMAIL resolves.
        """
        if settings.MCP_HOUSEHOLD_ID:
            user_id: Optional[str] = None
            if settings.MCP_USER_EMAIL:
                res = await db.execute(
                    select(User.id).where(
                        func.lower(User.email) == settings.MCP_USER_EMAIL.strip().lower()
                    )
                )
                user_id = res.scalar_one_or_none()
            return settings.MCP_HOUSEHOLD_ID.strip(), user_id

        if settings.MCP_USER_EMAIL:
            res = await db.execute(
                select(User).where(
                    func.lower(User.email) == settings.MCP_USER_EMAIL.strip().lower()
                )
            )
            user = res.scalar_one_or_none()
            if not user or not user.household_id:
                raise ValueError("Utilisateur MCP introuvable ou sans foyer configuré.")
            return user.household_id, user.id

        raise ValueError(
            "MCP_USER_EMAIL ou MCP_HOUSEHOLD_ID doit être configuré sur le serveur."
        )

    @staticmethod
    async def resume_finances(
        db: AsyncSession,
        household_id: str,
        user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Outil 1 : Vue d'ensemble financière agrégée (zéro IBAN, zéro libellé bancaire).
        """
        accounts = await AccountService.list_accounts(
            db, household_id, include_inactive=False
        )
        balances_map = await AccountService.calculate_balances_batch(db, accounts)

        by_type: Dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        total_balance = Decimal("0")
        treasury_balance = Decimal("0")
        savings_balance = Decimal("0")

        for acc in accounts:
            bal = Decimal(str(balances_map.get(acc.id, Decimal("0"))))
            acc_type = acc.type.value if hasattr(acc.type, "value") else str(acc.type)
            by_type[acc_type] += bal
            total_balance += bal
            if acc_type in (AccountType.CHECKING.value, AccountType.CASH.value, AccountType.OTHER.value):
                treasury_balance += bal
            elif acc_type in (AccountType.SAVINGS.value, AccountType.INVESTMENT.value):
                savings_balance += bal

        repartition_comptes = [
            {
                "type": t,
                "libelle": ACCOUNT_TYPE_LABELS.get(t, t),
                "solde_eur": round(float(val), 2),
            }
            for t, val in sorted(by_type.items(), key=lambda kv: -float(kv[1]))
        ]

        # Reste à vivre réel (Safe-to-Spend) via moteur officiel Mimo
        safe_to_spend = await ProjectionService.calculate_safe_to_spend(db, household_id)

        # Estimation mensuelle des revenus et charges fixes récurrents actifs (sans noms bruts sensibles)
        today = date.today()
        tpl_res = await db.execute(
            select(RecurringTemplate).where(
                RecurringTemplate.household_id == household_id,
                RecurringTemplate.is_active == "true",
            )
        )
        recurring_income_monthly = Decimal("0")
        recurring_expense_monthly = Decimal("0")
        for tpl in tpl_res.scalars().all():
            if tpl.end_date and tpl.end_date < today:
                continue
            factor = _to_monthly_factor(tpl.frequency, tpl.custom_days)
            monthly_val = abs(Decimal(str(tpl.amount))) * factor
            if tpl.type == "INCOME":
                recurring_income_monthly += monthly_val
            elif tpl.type == "EXPENSE":
                recurring_expense_monthly += monthly_val

        # Moyenne des revenus / dépenses réalisés sur les 3 derniers mois complets + mois en cours
        start_3m = (today.replace(day=1) - relativedelta(months=2))
        tx_res = await db.execute(
            select(
                Transaction.type,
                func.coalesce(func.sum(func.abs(Transaction.amount)), 0),
            )
            .where(
                Transaction.household_id == household_id,
                Transaction.deleted_at.is_(None),
                Transaction.state == TransactionState.REALIZED,
                Transaction.transaction_date >= start_3m,
                Transaction.transaction_date <= today,
                Transaction.type.in_([TransactionType.INCOME, TransactionType.EXPENSE]),
            )
            .group_by(Transaction.type)
        )
        realized_3m = {row[0]: Decimal(str(row[1])) for row in tx_res.all()}
        avg_income_3m = round(float(realized_3m.get(TransactionType.INCOME, Decimal("0")) / Decimal("3")), 2)
        avg_expense_3m = round(float(realized_3m.get(TransactionType.EXPENSE, Decimal("0")) / Decimal("3")), 2)

        # Projets actifs (non archivés)
        active_projects = await ProjectService.list_projects(
            db, household_id, include_archived=False
        )
        projects_summary = [
            {
                "nom": p.name,
                "statut": p.status.value if hasattr(p.status, "value") else str(p.status),
                "budget_cible_eur": round(float(p.total_budget), 2) if p.total_budget is not None else None,
                "depenses_prevues_eur": round(float(p.total_planned_amount or 0), 2),
                "depenses_realisees_eur": round(float(p.realized_amount or 0), 2),
                "avancement_pct": round(float(p.progress_percentage or 0), 1),
            }
            for p in active_projects
        ]

        # Objectifs d'épargne actifs (personnels + foyer, non archivés)
        goal_svc = GoalService(db)
        household_goals = await goal_svc.list_goals(
            household_id=household_id,
            include_archived=False,
        )
        personal_goals = (
            await goal_svc.list_goals(user_id=user_id, include_archived=False)
            if user_id
            else []
        )
        goals_by_id = {g.id: g for g in [*household_goals, *personal_goals]}
        goals = await goal_svc.enrich_goals_with_realized_amounts(
            list(goals_by_id.values())
        )
        goals_summary = [
            {
                "nom": g.name,
                "montant_actuel_eur": round(float(g.current_amount or 0), 2),
                "montant_cible_eur": round(float(g.target_amount), 2) if g.target_amount is not None else None,
                "avancement_pct": round(float(g.progress_percentage or 0), 1) if g.progress_percentage is not None else None,
                "date_cible": g.target_date.isoformat() if g.target_date else None,
            }
            for g in goals
        ]

        monthly_charges_ref = max(float(recurring_expense_monthly), avg_expense_3m)
        months_of_runway = (
            round(float(total_balance) / monthly_charges_ref, 2)
            if monthly_charges_ref > 0
            else None
        )

        return {
            "date_reference": today.isoformat(),
            "devise": "EUR",
            "patrimoine_total_eur": round(float(total_balance), 2),
            "tresorerie_disponible_eur": round(float(treasury_balance), 2),
            "epargne_et_placements_eur": round(float(savings_balance), 2),
            "nombre_comptes_actifs": len(accounts),
            "repartition_par_type": repartition_comptes,
            "reste_a_vivre": {
                "safe_to_spend_eur": round(float(safe_to_spend.get("safe_to_spend", 0)), 2),
                "solde_courant_eur": round(float(safe_to_spend.get("current_balance", 0)), 2),
                "charges_engagees_eur": round(float(safe_to_spend.get("committed_expenses", 0)), 2),
                "jours_avant_prochain_revenu": safe_to_spend.get("days_until_next_income"),
                "date_horizon": safe_to_spend.get("horizon_date"),
                "statut": safe_to_spend.get("status"),
            },
            "flux_mensuels": {
                "revenus_recurrents_estimes_eur": round(float(recurring_income_monthly), 2),
                "charges_recurrentes_estimees_eur": round(float(recurring_expense_monthly), 2),
                "capacite_epargne_recurrente_eur": round(
                    float(recurring_income_monthly - recurring_expense_monthly), 2
                ),
                "moyenne_revenus_realises_3m_eur": avg_income_3m,
                "moyenne_depenses_realisees_3m_eur": avg_expense_3m,
                "matelas_en_mois_de_charges": months_of_runway,
            },
            "projets_actifs": projects_summary,
            "objectifs_actifs": goals_summary,
        }

    @staticmethod
    async def depenses_par_categorie(
        db: AsyncSession,
        household_id: str,
        months: int = 3,
        year: Optional[int] = None,
        month: Optional[int] = None,
        include_projected: bool = False,
    ) -> Dict[str, Any]:
        """
        Outil 2 : Totaux agrégés par mois et par catégorie (zéro libellé individuel).
        """
        today = date.today()
        months = max(1, min(int(months or 3), 12))

        if year and month:
            start_dt = date(year, month, 1)
            end_dt = (start_dt + relativedelta(months=1)) - relativedelta(days=1)
        elif year:
            start_dt = date(year, 1, 1)
            end_dt = date(year, 12, 31)
        else:
            start_dt = (today.replace(day=1) - relativedelta(months=months - 1))
            end_dt = (today.replace(day=1) + relativedelta(months=1)) - relativedelta(days=1)

        allowed_states = (
            [TransactionState.REALIZED, TransactionState.PENDING, TransactionState.PROJECTED]
            if include_projected
            else [TransactionState.REALIZED]
        )

        stmt = (
            select(
                extract("year", Transaction.transaction_date).label("yr"),
                extract("month", Transaction.transaction_date).label("mo"),
                Transaction.type,
                func.coalesce(Category.name, "Sans catégorie").label("cat_name"),
                func.sum(func.abs(Transaction.amount)).label("total"),
                func.count(Transaction.id).label("tx_count"),
            )
            .outerjoin(Category, Transaction.category_id == Category.id)
            .where(
                and_(
                    Transaction.household_id == household_id,
                    Transaction.deleted_at.is_(None),
                    Transaction.state.in_(allowed_states),
                    Transaction.type.in_([TransactionType.EXPENSE, TransactionType.INCOME]),
                    Transaction.transaction_date >= start_dt,
                    Transaction.transaction_date <= end_dt,
                )
            )
            .group_by("yr", "mo", Transaction.type, "cat_name")
            .order_by("yr", "mo")
        )
        res = await db.execute(stmt)

        monthly_buckets: Dict[str, Dict[str, Any]] = {}
        global_expense_by_cat: Dict[str, float] = defaultdict(float)
        global_income_by_cat: Dict[str, float] = defaultdict(float)

        for yr, mo, tx_type, cat_name, total, tx_count in res.all():
            key = f"{int(yr):04d}-{int(mo):02d}"
            if key not in monthly_buckets:
                monthly_buckets[key] = {
                    "mois": key,
                    "total_depenses_eur": 0.0,
                    "total_revenus_eur": 0.0,
                    "depenses": [],
                    "revenus": [],
                }
            amount_f = round(float(total or 0), 2)
            entry = {
                "categorie": str(cat_name),
                "total_eur": amount_f,
                "nombre_operations": int(tx_count or 0),
            }
            if tx_type == TransactionType.EXPENSE:
                monthly_buckets[key]["depenses"].append(entry)
                monthly_buckets[key]["total_depenses_eur"] = round(
                    monthly_buckets[key]["total_depenses_eur"] + amount_f, 2
                )
                global_expense_by_cat[str(cat_name)] += amount_f
            else:
                monthly_buckets[key]["revenus"].append(entry)
                monthly_buckets[key]["total_revenus_eur"] = round(
                    monthly_buckets[key]["total_revenus_eur"] + amount_f, 2
                )
                global_income_by_cat[str(cat_name)] += amount_f

        mois_list = []
        for key in sorted(monthly_buckets.keys()):
            b = monthly_buckets[key]
            b["depenses"].sort(key=lambda x: -x["total_eur"])
            b["revenus"].sort(key=lambda x: -x["total_eur"])
            b["flux_net_eur"] = round(b["total_revenus_eur"] - b["total_depenses_eur"], 2)
            mois_list.append(b)

        nb_months = max(1, len(mois_list))
        top_depenses = [
            {
                "categorie": cat,
                "total_periode_eur": round(val, 2),
                "moyenne_mensuelle_eur": round(val / nb_months, 2),
            }
            for cat, val in sorted(global_expense_by_cat.items(), key=lambda kv: -kv[1])
        ]
        top_revenus = [
            {
                "categorie": cat,
                "total_periode_eur": round(val, 2),
                "moyenne_mensuelle_eur": round(val / nb_months, 2),
            }
            for cat, val in sorted(global_income_by_cat.items(), key=lambda kv: -kv[1])
        ]

        return {
            "periode": {
                "du": start_dt.isoformat(),
                "au": end_dt.isoformat(),
                "inclut_prevu": include_projected,
            },
            "totaux_depenses_par_categorie": top_depenses,
            "totaux_revenus_par_categorie": top_revenus,
            "detail_par_mois": mois_list,
        }

    @staticmethod
    async def projection(
        db: AsyncSession,
        household_id: str,
        months: int = 6,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        exclude_future_income: bool = False,
    ) -> Dict[str, Any]:
        """
        Outil 3 : Projections mensuelles exactes calculées par ProjectionService.
        """
        today = date.today()
        if start_date and end_date:
            if start_date > end_date:
                end_date = start_date
            s_year, s_month = start_date.year, start_date.month
            e_year, e_month = end_date.year, end_date.month
        else:
            clamped_months = max(1, min(int(months or 6), 60))
            s_year, s_month = today.year, today.month
            end_dt = date(s_year, s_month, 1) + relativedelta(months=clamped_months - 1)
            e_year, e_month = end_dt.year, end_dt.month

        raw_projections = await ProjectionService.calculate_range_projections(
            db=db,
            household_id=household_id,
            start_year=s_year,
            start_month=s_month,
            end_year=e_year,
            end_month=e_month,
            start_date=start_date,
            end_date=end_date,
            exclude_future_income=exclude_future_income,
        )

        months_out: List[Dict[str, Any]] = []
        deficit_months = 0
        min_balance_overall: Optional[float] = None
        min_balance_month: Optional[str] = None

        for p in raw_projections:
            inc = round(float(p.get("income", 0)), 2)
            exp = round(abs(float(p.get("expense", 0))), 2)
            net = round(inc - exp, 2)
            bal_end = round(float(p.get("balance", 0)), 2)
            min_bal = round(float(p.get("min_balance", bal_end)), 2)
            treasury_end = round(float(p.get("treasury_balance", bal_end)), 2)
            min_treasury = round(float(p.get("min_treasury_balance", treasury_end)), 2)
            label = f"{int(p['year']):04d}-{int(p['month']):02d}"

            if net < 0 or min_treasury < 0:
                deficit_months += 1
            if min_balance_overall is None or min_bal < min_balance_overall:
                min_balance_overall = min_bal
                min_balance_month = label

            months_out.append(
                {
                    "mois": label,
                    "revenus_eur": inc,
                    "depenses_eur": exp,
                    "flux_net_eur": net,
                    "point_bas_avant_salaire_eur": min_bal,
                    "solde_fin_de_mois_eur": bal_end,
                    "tresorerie_point_bas_eur": min_treasury,
                    "tresorerie_fin_de_mois_eur": treasury_end,
                }
            )

        return {
            "options": {
                "du": start_date.isoformat() if start_date else f"{s_year:04d}-{s_month:02d}",
                "au": end_date.isoformat() if end_date else f"{e_year:04d}-{e_month:02d}",
                "sans_revenus_futurs": exclude_future_income,
            },
            "synthese": {
                "nombre_mois": len(months_out),
                "mois_deficitaires": deficit_months,
                "point_bas_global_eur": min_balance_overall,
                "mois_point_bas": min_balance_month,
                "solde_final_avant_salaire_eur": (
                    months_out[-1]["point_bas_avant_salaire_eur"] if months_out else 0.0
                ),
                "solde_final_fin_de_mois_eur": (
                    months_out[-1]["solde_fin_de_mois_eur"] if months_out else 0.0
                ),
            },
            "mois": months_out,
        }

    @staticmethod
    async def simuler_achat(
        db: AsyncSession,
        household_id: str,
        nom: str,
        montant: float,
        mode_paiement: str = "DIRECT",
        nombre_mensualites: Optional[int] = None,
        date_debut: Optional[date] = None,
        est_epargne: bool = False,
    ) -> Dict[str, Any]:
        """
        Outil 4 : Simulation What-If pure (strictement lecture seule, 0 écriture BDD).
        Réutilise exactement ProjectionService.simulate_purchase.
        """
        if montant <= 0:
            raise ValueError("Le montant doit être strictement supérieur à 0.")

        mode = (mode_paiement or "DIRECT").upper()
        if mode not in ("DIRECT", "INSTALLMENTS", "RECURRING"):
            raise ValueError("mode_paiement doit être DIRECT, INSTALLMENTS ou RECURRING.")

        start_dt = date_debut or date.today()
        total_amount = montant if mode in ("DIRECT", "INSTALLMENTS") else None
        monthly_amount = montant if mode == "RECURRING" else None
        installments_count = (
            max(2, min(int(nombre_mensualites), 60))
            if nombre_mensualites is not None
            else (3 if mode == "INSTALLMENTS" else (12 if mode == "RECURRING" else 1))
        )

        sim = await ProjectionService.simulate_purchase(
            db=db,
            household_id=household_id,
            name=nom.strip()[:120],
            is_saving=bool(est_epargne),
            total_amount=total_amount,
            monthly_amount=monthly_amount,
            payment_type=mode,
            installments_count=installments_count,
            start_date=start_dt,
            account_id=None,
        )

        comparisons = sim.get("monthly_comparisons") or []
        min_bal = float(sim.get("min_projected_balance", 0))
        base_first = float(comparisons[0]["base_balance"]) if comparisons else 0.0

        # Estimation simple du délai de retour au solde initial d'avant achat
        recovery_month: Optional[str] = None
        for idx, m in enumerate(comparisons):
            if idx > 0 and float(m["simulated_balance"]) >= base_first:
                recovery_month = f"{int(m['year']):04d}-{int(m['month']):02d}"
                break

        # Calcul du coussin en mois de charges au point le plus bas
        today = date.today()
        start_3m = today.replace(day=1) - relativedelta(months=2)
        exp_res = await db.execute(
            select(func.coalesce(func.sum(func.abs(Transaction.amount)), 0)).where(
                Transaction.household_id == household_id,
                Transaction.deleted_at.is_(None),
                Transaction.state == TransactionState.REALIZED,
                Transaction.type == TransactionType.EXPENSE,
                Transaction.transaction_date >= start_3m,
                Transaction.transaction_date <= today,
            )
        )
        avg_exp = float(exp_res.scalar_one() or 0) / 3.0
        runway_at_lowest = round(min_bal / avg_exp, 2) if avg_exp > 0 else None

        return {
            "simulation": {
                "nom": nom.strip(),
                "mode_paiement": mode,
                "est_epargne": bool(est_epargne),
                "cout_total_eur": round(float(sim.get("total_cost", montant)), 2),
                "date_debut": start_dt.isoformat(),
                "duree_mois": sim.get("duration_months"),
            },
            "verdict": {
                "statut": sim.get("feasibility_status"),
                "faisable": sim.get("feasibility_status") != "DANGER",
                "message": sim.get("feasibility_message"),
                "solde_minimum_projete_eur": round(min_bal, 2),
                "mois_point_bas": sim.get("lowest_balance_month"),
                "mois_charges_restants_au_point_bas": runway_at_lowest,
                "mois_retour_solde_initial": recovery_month,
            },
            "comparaison_mensuelle": [
                {
                    "mois": f"{int(m['year']):04d}-{int(m['month']):02d}",
                    "solde_sans_achat_eur": round(float(m["base_balance"]), 2),
                    "solde_avec_achat_eur": round(float(m["simulated_balance"]), 2),
                    "cout_ce_mois_eur": round(float(m["sim_cost"]), 2),
                }
                for m in comparisons
            ],
            "note": "Simulation en lecture seule : aucune transaction ni objectif n'a été créé dans Mimo.",
        }
