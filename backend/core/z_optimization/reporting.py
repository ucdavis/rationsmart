import os
import logging
import numpy as np
import pandas as pd
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional
from pathlib import Path

import logging

from .utilities import (
    CALF_CARE_NOTES, CALF_FEEDINGS_PER_DAY, CALF_WEANING_AGE_DAYS,
    format_value_with_unit, safe_float, ensure_json_safe, milk_margin_message, milk_kg_to_litres,
    supported_milk_litres,
)
from .report_text import translate_message, translator
from .diet_tables import (
    forage_concentrate_ratio_from_proportions,
    compute_forage_concentrate_ratio,
    balance_kg,
    nutrient_balance_rows,
)
from .constraints_config import (
    CONSTRAINT_INFO_BASE, CONSTRAINT_PROFILES, UI_THRESHOLD_SPEC,
    get_constraint_profile, to_wire_units,
)

logger = logging.getLogger(__name__)



# Fixed recommendation sentences (also rows of report_text.xlsx).
SUCCESS_RECOMMENDATION = "Continue monitoring animal performance and adjust as needed."
CALF_RECOMMENDATION = (
    "Feed milk only, split between morning and evening. Solid-feed ration "
    "formulation does not apply to a calf (milk intake only, up to ~8 weeks of age)."
)

def _build_animal_information(cattle_info, env_grazing):
    """
    Build the standardized animal-information block shared by the diet
    recommendation and diet evaluation responses. Presentation layer only:
    each field is formatted for display; no engine values are altered.

    The milk fields are shown only for a Lactating Cow. For every other state they
    are displayed as 0 — mirroring diet_service._neutralize_lactation_fields — so the
    "Animal Information" block never shows milk values the engine did not use (a
    caller may submit a stray milk_production for a Dry Cow; the schema does not force
    it to 0, but the report must stay consistent with the computed ration).
    """
    is_lactating = getattr(cattle_info, 'physiological_state', None) == "Lactating Cow"
    milk_production = cattle_info.milk_production if is_lactating else 0
    days_in_milk = cattle_info.days_in_milk if is_lactating else 0
    tp_milk = cattle_info.tp_milk if is_lactating else 0
    fat_milk = cattle_info.fat_milk if is_lactating else 0
    return {
        'breed': cattle_info.breed or None,
        'physiological_state': getattr(cattle_info, 'physiological_state', None),
        'body_weight': format_value_with_unit(cattle_info.body_weight, 'Kg'),
        'bw_gain': format_value_with_unit(cattle_info.bw_gain, 'kg/day'),
        'bc_score': cattle_info.bc_score or None,
        'days_in_milk': format_value_with_unit(days_in_milk, 'Days'),
        'milk_production': format_value_with_unit(milk_production, 'Liter'),
        'tp_milk': format_value_with_unit(tp_milk, '%'),
        'fat_milk': format_value_with_unit(fat_milk, '%'),
        'parity': cattle_info.parity or None,
        'days_of_pregnancy': format_value_with_unit(cattle_info.days_of_pregnancy, 'Days'),
        'temperature': format_value_with_unit(cattle_info.temperature, '°C'),
        'distance': round(safe_float(cattle_info.distance), 2),
        'grazing': getattr(cattle_info, 'grazing', env_grazing == 1),
        'topography': cattle_info.topography
    }


def _build_margin_summary(milk_price, cost_per_liter, daily_cost, milk_qty, currency="$"):
    """
    Compare the user-supplied milk selling rate against the diet's cost per liter.

    Returns None when no milk price was supplied or `milk_qty` is non-positive
    (nothing to compare against). Otherwise returns the margin fields plus an
    explicit `comparison` verdict ("profitable" | "loss" | "break_even") and a
    human-readable `message`. The verdict uses the 2-dp-rounded margin, so a
    sub-cent difference reads as break-even — consistent with the displayed value.

    margin_per_liter = milk_price - cost_per_liter
    daily_iofc (Income Over Feed Cost) = milk_price * milk_qty - daily_cost
    """
    if milk_price is None or milk_qty <= 0:
        return None

    milk_price = float(milk_price)
    margin_per_liter = round(milk_price - cost_per_liter, 2)
    # Space multi-char currency codes ("VND 3.00") but not symbols ("$3.00"),
    # matching the HTML report banner's currency_display.
    cur = currency + " " if len(currency) > 1 else currency

    # `comparison` keys are a stable API contract; only the human text changed.
    if margin_per_liter > 0:
        comparison = "profitable"
    elif margin_per_liter < 0:
        comparison = "loss"
    else:
        comparison = "break_even"
    message = milk_margin_message(margin_per_liter, cur)

    return {
        "milk_price": round(milk_price, 2),
        "cost_per_liter": round(cost_per_liter, 2),
        "margin_per_liter": margin_per_liter,
        "daily_iofc": round(milk_price * milk_qty - daily_cost, 2),
        "is_positive": margin_per_liter >= 0,
        "comparison": comparison,
        "message": message,
    }


# Short unit shown next to a custom diet limit (the API's own unit keys).
_DIET_LIMIT_UNITS = {"pct_dm": "% DM", "mcal_day": "Mcal/day", "kg_day": "kg/day"}


def build_user_limits(
    feed_data_list: List[Dict[str, Any]],
    diet_limits: Optional[Dict[str, float]],
    physiological_state: str,
    diet_table: Any = None,
) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    """The limits the user set for a recommendation, for the report and the JSON.

    feed_data_list: the resolved feeds (FeedRecord dicts); fd_min / fd_max are the
    inclusion limits as typed, in kg/day as fed. diet_limits: the custom diet limits in
    WIRE units ({"ee_max": 3.0}, as stored in reports.custom_constraints). diet_table:
    post_results["diet_table"], for the amount each limited feed got in the diet;
    result_kg_asfed is None when there is no diet (a FAILED / ERROR run has no table).

    Returns None when the user set no limit, so callers add nothing and a report
    without limits stays exactly as before. English only; callers localize.
    """
    # Amount in the diet per feed. The engine's table has one row per selected feed in
    # the same order, so match by position: names are not unique (a custom feed may
    # share a library feed's name, and the same feed can be picked twice). By name only
    # if the row counts differ, which the API never produces.
    amounts: List[Optional[float]] = [None] * len(feed_data_list)
    if hasattr(diet_table, "to_dict") and len(diet_table):
        rows = diet_table.to_dict("records")
        if len(rows) == len(feed_data_list):
            amounts = [float(r.get("Inclusion_AF_kg") or 0.0) for r in rows]
        else:
            by_name = {str(r.get("Ingredient") or ""): float(r.get("Inclusion_AF_kg") or 0.0) for r in rows}
            amounts = [by_name.get(f.get("fd_name") or "", 0.0) for f in feed_data_list]

    inclusion_limits = [
        {
            "feed_id": f.get("feed_id"),
            "feed_name": f.get("fd_name") or "",
            "min_kg_asfed": f.get("fd_min"),
            "max_kg_asfed": f.get("fd_max"),
            "result_kg_asfed": round(amount, 2) if amount is not None else None,
        }
        for f, amount in zip(feed_data_list, amounts)
        if f.get("fd_min") is not None or f.get("fd_max") is not None
    ]

    try:
        defaults = get_constraint_profile(physiological_state, profiles=CONSTRAINT_PROFILES)["thresholds"]
    except KeyError:
        defaults = {}
    diet = diet_limits or {}
    # UI_THRESHOLD_SPEC order: the same keys, in the same order, the API accepts.
    diet_limit_rows = [
        {
            "key": key,
            "label": CONSTRAINT_INFO_BASE[key]["display_name"],
            "direction": spec["direction"],
            "value": diet[key],
            "default": to_wire_units(key, defaults[key]) if key in defaults else None,
            "unit": _DIET_LIMIT_UNITS[spec["unit"]],
        }
        for key, spec in UI_THRESHOLD_SPEC.items()
        if diet.get(key) is not None
    ]

    if not inclusion_limits and not diet_limit_rows:
        return None
    return {"inclusion_limits": inclusion_limits, "diet_limits": diet_limit_rows}


def build_diet_response(
    optimization_results: Dict[str, Any],
    cattle_info: Any,
    simulation_id: str,
    report_id: str,
    user_name: str,
    currency: str = "$",
    name_map: Optional[Dict[str, str]] = None,
    translate: Optional[Callable[..., str]] = None,
    user_limits: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """
    SINGLE SOURCE OF TRUTH: Builds the formatted JSON response for both
    the API response and the background PDF report.

    name_map: optional {english_feed_name: translated_name}. When provided, each
    diet row gains a localized `display_name` (additive — English `feed_name` is
    preserved). Applied at the display layer only; the optimizer's English names
    are untouched.

    translate: optional report_text.translator(lang). Puts the three message lists the
    app shows (additional_information.violated_parameters / recommendations and
    `warnings`) in the user's language; English for anything without a translation.
    Status fields the app branches on (diet_status, diet_rating, worst_constraints)
    stay English.

    user_limits: optional build_user_limits() result. When given, the response gains
    `user_limits` with a localized `display_name` per feed and `display_label` per diet
    limit (English `feed_name` / `label` / `key` kept). Absent when the user set none.
    """
    name_map = name_map or {}
    t = translate or translator(None)
    post_results = optimization_results.get('post_results', {})
    
    # Get derived grazing status from engine results
    animal_reqs = optimization_results.get('animal_requirements', {})
    env_grazing = animal_reqs.get('Env_Grazing', 0)
    
    # 1. Animal Information (Formatted)
    animal_information = _build_animal_information(cattle_info, env_grazing)

    # 2. Least Cost Diet
    diet_table = post_results.get('diet_table', [])
    least_cost_diet = []
    total_diet_cost = 0.0
    
    if hasattr(diet_table, 'to_dict'):
        diet_records = diet_table.to_dict('records')
    else:
        diet_records = diet_table if isinstance(diet_table, list) else []
        
    for feed in diet_records:
        quantity_kg_day = feed.get('Inclusion_AF_kg', 0.0)
        if quantity_kg_day > 0:
            feed_cost = feed.get('Total_Cost', 0.0)
            total_diet_cost += feed_cost
            ingredient = feed.get('Ingredient') if feed.get('Ingredient') is not None else ""
            least_cost_diet.append({
                'feed_name': ingredient,
                'display_name': name_map.get(ingredient, ingredient),
                'quantity_kg_per_day': round(quantity_kg_day, 2),
                'price_per_kg': round(feed.get('Cost_per_kg', 0.0), 2),
                'daily_cost': round(feed_cost, 2)
            })

    # 3. Environmental Impact
    methane_report = post_results.get('methane_report', {})
    environmental_impact = {
        'methane_production_grams_per_day': 0.0,
        'methane_yield_grams_per_kg_dmi': 0.0,
        'methane_intensity_grams_per_kg_ecm': 0.0,
        'Ym (%)': 0.0,
        'classification': "Unknown"
    }
    
    # Mapping for human-readable methane efficiency descriptions
    METHANE_DESC_MAP = {
        "Extremely Low": "Highly efficient; very little energy lost to methane.",
        "Very Low": "Efficient diet.",
        "Low": "Good efficiency.",
        "Average": "The typical range for most cattle.",
        "High": "Inefficient; indicates potential for diet improvement.",
        "Very High": "Highly inefficient; likely very low-quality forage."
    }

    if hasattr(methane_report, 'to_dict'):
        methane_dict = methane_report.to_dict('records')
        if methane_dict:
            methane_lookup = {row['Metric']: row['Value'] for row in methane_dict}
            short_class = methane_lookup.get('Classification', 'Average')
            # Methane Intensity is None for a non-lactating state (rsm_calculate_methane_
            # emissions omits it — see the gate and rationale there) and must stay None
            # here rather than fall back to 0.0, which would read as "zero emissions"
            # instead of "not applicable to this animal".
            m_intensity_raw = methane_lookup.get('Methane Intensity (g/kg ECM)')
            environmental_impact = {
                'methane_production_grams_per_day': round(float(methane_lookup.get('Methane Production (g/day)', 0.0)), 2) if 'Methane Production (g/day)' in methane_lookup else 0.0,
                'methane_yield_grams_per_kg_dmi': round(float(methane_lookup.get('Methane Yield (g/kg DMI)', 0.0)), 2) if 'Methane Yield (g/kg DMI)' in methane_lookup else 0.0,
                'methane_intensity_grams_per_kg_ecm': round(float(m_intensity_raw), 2) if m_intensity_raw is not None else None,
                'Ym (%)': round(float(methane_lookup.get('Ym (%)', 0.0)), 2) if 'Ym (%)' in methane_lookup else 0.0,
                'classification': short_class
            }

    # 4. Nutritional Details
    nutritional_details = []
    nutrient_comparison = post_results.get('nutrient_comparison', [])
    if hasattr(nutrient_comparison, 'to_dict'):
        for row in nutrient_comparison.to_dict('records'):
            nutritional_details.append({
                'parameter': row.get('Nutrient', ''),
                'supply': round(row.get('Supplied', 0.0), 2),
                'target': round(row.get('Target', 0.0), 2),
                'unit': row.get('Unit', '')
            })

    # 5. Diet Proportions
    proportions = []
    dt_proportions = post_results.get('dt_proportions', [])
    if hasattr(dt_proportions, 'to_dict'):
        for row in dt_proportions.to_dict('records'):
            proportions.append({
                'category': row.get('Name', ''),
                'af_kg': round(row.get('AF_kg', 0.0), 2),
                'dm_kg': round(row.get('DM_kg', 0.0), 2),
                'af_percent': round(row.get('AF_prop', 0.0), 1),
                'dm_percent': round(row.get('DM_prop', 0.0), 1)
            })

    # 6. Status and Intake
    messages_obj = post_results.get('constraint_messages', {})
    if not messages_obj and optimization_results.get('status') in ['FAILED', 'ERROR']:
        # Pull messages from post_results if constraint_messages is missing (Failure path)
        messages_obj = {
            'status': post_results.get('status', optimization_results.get('status')),
            'messages': post_results.get('messages', [])
        }

    daily_cost = float(post_results.get('total_cost', 0.0))
    # Only a Lactating Cow has a milk yield to cost against; mirror the engine-side
    # neutralization so cost-per-liter / margin stay consistent even if a caller sent
    # a stray milk_production for a non-lactating state.
    is_lactating = getattr(cattle_info, 'physiological_state', None) == "Lactating Cow"
    milk_prod = float(cattle_info.milk_production) if is_lactating else 0.0
    cost_per_liter = round(daily_cost / milk_prod, 2) if milk_prod > 0 else 0.0

    # Milk selling rate vs. diet cost-per-liter comparison (optional input).
    milk_price = getattr(cattle_info, 'milk_price', None)
    if milk_price is None:
        milk_price = post_results.get('milk_price')
    margin_summary = _build_margin_summary(
        milk_price, cost_per_liter, daily_cost, milk_prod, currency
    )

    # Get dry matter intake
    dt_kg = post_results.get('Dt_kg', {})
    dry_matter_intake = 0.0
    if hasattr(dt_kg, 'to_dict'):
        dt_dict = dt_kg.to_dict('records')
        for row in dt_dict:
            if row.get('Ingr_Name') == 'Total':
                dry_matter_intake = round(float(row.get('Intake_DM', 0.0)), 2)
                break
        else:
            dry_matter_intake = round(sum(float(row.get('Intake_DM', 0.0)) for row in dt_dict), 2)
    
    # Check for failure status
    diet_rating = messages_obj.get('status', 'UNKNOWN').upper()
    status_messages = messages_obj.get('messages', [])
    
    # Positive messaging for SUCCESS
    if diet_rating == "SUCCESS":
        status_messages = ["This diet is well-balanced and meets all nutritional requirements."]
        
    if not status_messages and optimization_results.get('error_message'):
        status_messages = [optimization_results.get('error_message')]

    # 7. Advice Engine Integration (Optional/Pluggable)
    recommendations = [msg for msg in status_messages if 'recommendation' in msg.lower() or 'suggestion' in msg.lower()]
    
    # Try to use the new advice engine if enabled in config
    try:
        from .config import ENABLE_ADVICE_ENGINE
        if ENABLE_ADVICE_ENGINE:
            # Skip advice engine for SUCCESS to avoid fallback warnings
            if diet_rating not in ["SUCCESS", "PERFECT"]:
                from .advice_engine import get_recommendations
                # Worst constraints contains the raw reasons for failure
                worst_constraints = post_results.get('worst_constraints', [])
                # Feed table contains the ingredients selected (needed for balance checks)
                feed_table = post_results.get('diet_table', [])
                
                # Generate more helpful advice
                advice = get_recommendations(worst_constraints, feed_table if isinstance(feed_table, list) else [])
                if advice:
                    # Merge with any existing recommendations from the engine
                    for a in advice:
                        if a not in recommendations:
                            recommendations.append(a)
            else:
                # For SUCCESS, we can add a positive recommendation
                recommendations.append(SUCCESS_RECOMMENDATION)
    except Exception as e:
        logger.warning(f"Advice engine failed or disabled: {str(e)}")

    # NEW: Extract diet_status and violated_parameters for independent API keys
    diet_status_val = "Optimal" if diet_rating in ["SUCCESS", "PERFECT"] else "Unknown"
    violated_params_list = []
    
    is_capturing_violations = False
    for msg in status_messages:
        if not isinstance(msg, str):
            continue
        clean_msg = msg.strip()
        if clean_msg.startswith("Diet status:"):
            diet_status_val = clean_msg.replace("Diet status:", "").strip()
        elif any(header in clean_msg for header in ["Violated parameters:", "Critical issues:", "Key issues:"]):
            is_capturing_violations = True
        elif is_capturing_violations:
            # All lines after the header are actual violations
            if clean_msg:
                violated_params_list.append(clean_msg)

    # B4: soft-limit breaches, surfaced in `warnings` below. violated_parameters has
    # carried these all along, but only as text nested under additional_information.
    advisory_warnings = (
        list(violated_params_list)
        if str(messages_obj.get('status', '')).lower() == 'advisory'
        else []
    )

    # Forage-to-concentrate ratio on a fresh-matter (as-fed) basis, e.g. "60:40".
    forage_concentrate_ratio = forage_concentrate_ratio_from_proportions(
        post_results.get('dt_proportions'), post_results.get('dt_forages')
    )

    # Build final structure
    response_data = {
        'report_info': {
            'simulation_id': simulation_id,
            'report_id': report_id,
            'user_name': user_name,
            # With its UTC offset, so the app shows the reader's local time (REC-02-D).
            'generated_date': datetime.now(timezone.utc).isoformat(),
            'diet_rating': diet_rating
        },
        'solution_summary': {
            'daily_cost': round(daily_cost, 2),
            'cost_per_liter': round(cost_per_liter, 2),
            'currency': currency,
            'milk_production': animal_information.get('milk_production', '0 Liter'),
            'dry_matter_intake': format_value_with_unit(dry_matter_intake, 'kg/day') if dry_matter_intake > 0 else "0 kg/day",
            'predicted_water_intake': format_value_with_unit(post_results.get('water_intake', 0.0), 'L/day') if post_results.get('water_intake', 0.0) > 0 else "0 L/day",
            'forage_concentrate_ratio': forage_concentrate_ratio,
            'margin_summary': margin_summary
        },
        'animal_information': animal_information,
        'least_cost_diet': least_cost_diet,
        'diet_proportions': proportions,
        'nutritional_details': nutritional_details,
        'total_diet_cost': round(total_diet_cost, 2),
        'environmental_impact': environmental_impact,
        'additional_information': {
            'diet_status': diet_status_val,
            'violated_parameters': [translate_message(m, t, name_map) for m in violated_params_list],
            'worst_constraints': post_results.get('worst_constraints', []),
            'recommendations': [t(r) for r in recommendations[:1]]
        },
        # Two kinds of "we could not fully honour what you asked for", both of which used
        # to be invisible to a caller that only read `status`:
        #  - B2: safety caps that overrode a per-feed limit the user entered. Previously
        #    the clamp happened silently — a farmer could ask for 2 kg of an ingredient,
        #    receive 0.13 kg, and be told the diet was optimal.
        #  - B4: a soft whole-ration limit the optimizer minimised but still exceeded
        #    (ndf_max / starch_max / ee_max are cost penalties, not hard constraints), so
        #    `status` stays SUCCESS while the diet sits above the caller's own ceiling.
        # Only *advisory* breaches belong here. post_feasibility_warnings marks a breach
        # `critical` when a hard constraint failed; those already drive diet_status and
        # allow_report, and repeating them as warnings would read as duplicate errors.
        'warnings': [
            translate_message(m, t, name_map)
            for m in list(post_results.get('bound_warnings') or []) + advisory_warnings
        ],
    }

    # The limits the user set, so the app can show what shaped this diet. Only when
    # there are any: a diet without limits keeps exactly the response it had.
    if user_limits:
        response_data['user_limits'] = {
            'inclusion_limits': [
                {**f, 'display_name': name_map.get(f['feed_name'], f['feed_name'])}
                for f in user_limits.get('inclusion_limits', [])
            ],
            'diet_limits': [
                {**d, 'display_label': t(d['label'])}
                for d in user_limits.get('diet_limits', [])
            ],
        }

    return ensure_json_safe(response_data)

def build_calf_recommendation_response(
    animal_requirements: Dict[str, Any],
    cattle_info: Any,
    simulation_id: str,
    report_id: str,
    translate: Optional[Callable[..., str]] = None,
) -> Dict[str, Any]:
    """Build the API response for a Baby Calf/Heifer recommendation.

    A baby calf has no least-cost solid-feed ration — the recommendation IS the
    milk-feeding schedule (morning / evening / total litres) produced by the
    requirements path. No optimizer output is involved. Water intake is intentionally
    omitted: it is only computed in the post-optimization diet step, which a calf never
    runs (see the animal-category plan). `solution_status="MILK_FEEDING_ONLY"` signals
    to the frontend that this is a milk schedule, not a solved ration.

    `calf_milk_feeding_plan` is the block the PWA's Calf Milk Feeding card reads (W13):
    the daily target before rounding, the feedings, the rounded amounts actually fed,
    the weaning age (for the app's "Wean by" tile only; the report no longer prints it,
    CALF-1) and the care notes (translated), which open with the growth and weaning advice.
    """
    t = translate or translator(None)
    milk_total = float(animal_requirements.get("milk_total", 0) or 0)
    milk_morning = float(animal_requirements.get("milk_morning", 0) or 0)
    milk_evening = float(animal_requirements.get("milk_evening", 0) or 0)
    dmi = float(animal_requirements.get("Trg_Dt_DMIn", 0) or 0)
    an_bw = float(animal_requirements.get("An_BW", 0) or 0)
    intake_pct_bw = round((dmi / an_bw) * 100, 2) if an_bw > 0 else 0.0

    animal_information = _build_animal_information(
        cattle_info, animal_requirements.get("Env_Grazing", 0)
    )

    response_data = {
        "simulation_id": simulation_id,
        "report_id": report_id,
        "physiological_state": "Baby Calf/Heifer",
        "solution_status": "MILK_FEEDING_ONLY",
        "animal_information": animal_information,
        "calf_feeding_schedule": {
            "daily_milk_allowance_liters": round(milk_total, 1),
            "morning_liters": round(milk_morning, 1),
            "evening_liters": round(milk_evening, 1),
            "table": [
                {"feeding_time": "Morning", "milk_liters": round(milk_morning, 1)},
                {"feeding_time": "Evening", "milk_liters": round(milk_evening, 1)},
                {"feeding_time": "Total per Day", "milk_liters": round(milk_total, 1)},
            ],
        },
        "calf_milk_feeding_plan": {
            "daily_milk_volume_l": round(dmi, 2),
            "feedings_per_day": CALF_FEEDINGS_PER_DAY,
            "per_feeding_l": round(milk_morning, 1),
            "daily_milk_fed_l": round(milk_total, 1),
            "estimated_weaning_age_days": CALF_WEANING_AGE_DAYS,
            "notes": [t(note) for note in CALF_CARE_NOTES],
        },
        "animal_requirements": {
            "dry_matter_intake": format_value_with_unit(round(dmi, 2), "kg/day"),
            "intake_pct_bw": format_value_with_unit(intake_pct_bw, "%BW"),
        },
        "recommendations": [t(CALF_RECOMMENDATION)],
        "warnings": [],
    }
    return ensure_json_safe(response_data)


def build_evaluation_response(
    evaluation_results: Dict[str, Any],
    cattle_info: Any,
    simulation_id: str,
    report_id: str,
    currency: str,
    country_name: str,
    feed_evaluation: List[Any],
    feeds: List[Any],
    name_map: Optional[Dict[str, str]] = None,
    type_map: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    SINGLE SOURCE OF TRUTH: Builds the formatted JSON response for both
    the API response and the background PDF report for diet evaluation.

    name_map / type_map: optional {english: translated} for feed names and feed
    types. When provided, each feed_breakdown row gains localized display_name /
    display_type (additive — English feed_name/feed_type preserved). Display layer
    only; the engine's internal English names are untouched.
    """
    name_map = name_map or {}
    type_map = type_map or {}
    milk_support = evaluation_results.get("milk_support", {})
    post_results = evaluation_results.get("post_results", {})
    ingredient_amounts_dm = evaluation_results.get("ingredient_amounts_dm", [])
    ingredient_amounts_af = evaluation_results.get("ingredient_amounts_af", [])
    f_nd = evaluation_results.get("f_nd", {})
    animal_requirements = evaluation_results.get("animal_requirements", {})

    # 0. Animal Information (Standardized format for consistency)
    env_grazing = animal_requirements.get('Env_Grazing', 0)
    
    animal_information = _build_animal_information(cattle_info, env_grazing)

    # Milk-derived fields (milk supported, limiting nutrient, cost per litre, milk-price
    # margin) apply to a Lactating Cow only. For any other state they are None -- "not
    # applicable to this animal", never 0.0 -- mirroring predict_total_milk_supported's
    # gate and build_diet_response's is_lactating check. Gated on the state here too, so
    # the contract holds even if an engine value leaks through.
    is_lactating = getattr(cattle_info, 'physiological_state', None) == "Lactating Cow"

    def _milk_metric(key):
        if not is_lactating:
            return None
        return round(milk_support.get(key, 0.0), 2)

    def _milk_litres(key):
        # The engine's supported milk is in kg; the report and the app show litres.
        return milk_kg_to_litres(_milk_metric(key))

    # 1. Milk Production Analysis
    milk_production_analysis = {
        "target_production_kg_per_day": round(milk_support.get("Milk_Target_Production", 0.0), 2),
        "milk_supported_by_energy_kg_per_day": _milk_metric("Milk_Energy_Supported"),
        "milk_supported_by_protein_kg_per_day": _milk_metric("Milk_Protein_Supported"),
        "actual_milk_supported_kg_per_day": _milk_metric("Milk_Supported"),
        # The same milk in litres (all milk is shown in L/day, like the report). The
        # target already is litres: it is what the user typed (Trg_MilkProd_L).
        "target_production_l_per_day": round(milk_support.get("Milk_Target_Production", 0.0), 2),
        "milk_supported_by_energy_l_per_day": _milk_litres("Milk_Energy_Supported"),
        "milk_supported_by_protein_l_per_day": _milk_litres("Milk_Protein_Supported"),
        "actual_milk_supported_l_per_day": _milk_litres("Milk_Supported"),
        "limiting_nutrient": milk_support.get("Limiting_Nutrient", "Unknown") if is_lactating else None,
        "energy_available_mcal": round(milk_support.get("NEL_Available", 0.0), 2),
        "protein_available_g": round(milk_support.get("MP_Available_kg", 0.0) * 1000, 2),
        "warnings": [],
        "recommendations": []
    }

    # 2. Intake Evaluation
    intake_evaluation = {
        "intake_status": milk_support.get("DMI_Status", "Unknown"),
        "actual_intake_kg_per_day": round(milk_support.get("DMI_Actual", 0.0), 2),
        "target_intake_kg_per_day": round(milk_support.get("DMI_Target", 0.0), 2),
        "intake_difference_kg_per_day": round(milk_support.get("DMI_Difference", 0.0), 2),
        "intake_percentage": round(milk_support.get("DMI_Percent", 0.0), 2),
        "warnings": [],
        "recommendations": []
    }

    # 3. Cost Analysis
    # Milk selling rate vs. diet cost-per-liter comparison (optional input). For
    # evaluation, revenue uses the milk the diet actually supports, in LITRES (the
    # engine's kg / 1.03): the milk price is per litre, so cost per litre, margin per
    # litre and daily_iofc all use litres (same denominator as feed_cost_per_l_milk).
    # A non-lactating animal has no milk to cost against, so no margin either.
    margin_summary = None
    if is_lactating:
        eval_daily_cost = float(milk_support.get("Diet_Cost_Total_AF", 0.0))
        eval_cost_per_liter = float(milk_support.get("Feed_Cost_Per_L_Milk", 0.0))
        eval_milk_supported = supported_milk_litres(milk_support.get("Milk_Supported")) or 0.0
        milk_price = getattr(cattle_info, 'milk_price', None)
        if milk_price is None:
            milk_price = post_results.get('milk_price')
        margin_summary = _build_margin_summary(
            milk_price, eval_cost_per_liter, eval_daily_cost, eval_milk_supported, currency
        )

    cost_analysis = {
        "total_diet_cost_as_fed": round(milk_support.get("Diet_Cost_Total_AF", 0.0), 2),
        # Per kg of supported milk (as named; unchanged) and per litre (what the app shows
        # as "Cost/Litre Milk" and what margin_summary uses).
        "feed_cost_per_kg_milk": _milk_metric("Feed_Cost_Per_kg_Milk"),
        "feed_cost_per_l_milk": _milk_metric("Feed_Cost_Per_L_Milk"),
        "currency": currency,
        "margin_summary": margin_summary,
        "warnings": [],
        "recommendations": []
    }

    # 4. Methane Analysis
    methane_report = evaluation_results.get("methane_report", {})
    # None for a non-lactating state (evaluate_diet's own CH4_intensity gate, mirroring
    # rsm_calculate_methane_emissions) -- kept None rather than defaulted to 0.0, which
    # would read as "zero emissions" instead of "not applicable to this animal".
    _ch4_intensity_raw = milk_support.get("CH4_intensity")
    methane_analysis = {
        "methane_emission_mj_per_day": round(milk_support.get("CH4_MJ", 0.0), 2),
        "methane_production_g_per_day": round(milk_support.get("CH4_grams", 0.0), 2),
        "methane_yield_g_per_kg_dmi": round(milk_support.get("CH4_grams_per_kg_DMI", 0.0), 2),
        "methane_intensity_g_per_kg_ecm": round(_ch4_intensity_raw, 2) if _ch4_intensity_raw is not None else None,
        "Ym (%)": round(milk_support.get("MCR", 0.0), 2),
        "classification": "Normal",
        "warnings": [],
        "recommendations": []
    }

    # Mapping for human-readable methane efficiency descriptions
    METHANE_DESC_MAP = {
        "Extremely Low": "Highly efficient; very little energy lost to methane.",
        "Very Low": "Efficient diet.",
        "Low": "Good efficiency.",
        "Average": "The typical range for most cattle.",
        "High": "Inefficient; indicates potential for diet improvement.",
        "Very High": "Highly inefficient; likely very low-quality forage."
    }

    if hasattr(methane_report, 'to_dict'):
        methane_dict = methane_report.to_dict('records')
        if methane_dict:
            methane_lookup = {row['Metric']: row['Value'] for row in methane_dict}
            short_class = methane_lookup.get('Classification', 'Average')
            
            # Update with engine values for consistency
            methane_analysis["methane_production_g_per_day"] = round(float(methane_lookup.get('Methane Production (g/day)', 0.0)), 2)
            methane_analysis["methane_yield_g_per_kg_dmi"] = round(float(methane_lookup.get('Methane Yield (g/kg DMI)', 0.0)), 2)
            m_intensity_raw = methane_lookup.get('Methane Intensity (g/kg ECM)')
            methane_analysis["methane_intensity_g_per_kg_ecm"] = round(float(m_intensity_raw), 2) if m_intensity_raw is not None else None
            methane_analysis["Ym (%)"] = round(float(methane_lookup.get('Ym (%)', 0.0)), 2)
            methane_analysis["classification"] = short_class
    else:
        # Fallback to simple classification if report is missing
        mcr = milk_support.get("MCR", 0.0)
        if 5 <= mcr <= 7:
            short_class = "Average"
        elif mcr > 7:
            short_class = "High"
        else:
            short_class = "Low"
        methane_analysis["classification"] = short_class

    # 5. Nutrient Balance
    # Balance = supply - requirement (whole daily need, milk target included), from the
    # same rows as the report's Nutrient Balance table (diet_tables.nutrient_balance_rows),
    # so the app and the PDF agree. Ca/P are absorbable vs absorbable. Until 2026-12 the
    # energy/protein fields held what is left for milk after maintenance/pregnancy/growth
    # (still sent as milk_production_analysis.energy_available_mcal / protein_available_g),
    # Ca/P compared total supply with the absorbable need, and an NDF "balance" (NDF
    # eaten) was sent; that field is gone. `rows` feeds the app's Requirement / Supply /
    # Balance table (PWA request N25); it is [] and the balances None without engine data.
    balance_rows = nutrient_balance_rows(post_results.get("diet_supply_results"), animal_requirements)
    balance_by_key = {r["key"]: balance_kg(r) for r in balance_rows}   # Ca/P rows are g/d; fields stay kg
    nutrient_balance = {
        "dmi_balance_kg": balance_by_key.get("dmi"),
        "energy_balance_mcal": balance_by_key.get("energy"),
        "protein_balance_kg": balance_by_key.get("protein"),
        "calcium_balance_kg": balance_by_key.get("calcium"),
        "phosphorus_balance_kg": balance_by_key.get("phosphorus"),
        "rows": balance_rows,
        "warnings": [],
        "recommendations": []
    }

    # 6. Feed Breakdown (Preserving User Order)
    feed_breakdown = []
    # Create a mapping of feed_id to its index in the engine's f_nd results
    # The feeds list passed to evaluate_diet corresponds to f_nd order
    engine_feed_names = list(f_nd.get("Fd_Name", []))

    # Raw (unrounded) as-fed totals for the forage:concentrate ratio fallback, accumulated
    # by type over the same feeds that make it into feed_breakdown.
    fallback_forage_af = 0.0
    fallback_concentrate_af = 0.0

    for item in feed_evaluation:
        feed_id = item.feed_id
        # feeds may be ORM objects or plain dicts (from dataclasses.asdict)
        def _fid(f): return str(f["feed_id"] if isinstance(f, dict) else f.id)
        def _fname(f): return (f["fd_name"] if isinstance(f, dict) else f.fd_name) or ""
        feed_obj = next((f for f in feeds if _fid(f) == feed_id), None)
        if not feed_obj:
            continue

        # Find index in engine results
        try:
            idx = engine_feed_names.index(_fname(feed_obj))

            fname = _fname(feed_obj)
            ftype = f_nd["Fd_Type"][idx] if f_nd["Fd_Type"][idx] is not None else ""
            feed_breakdown.append({
                "feed_id": feed_id,
                "feed_name": fname,
                "display_name": name_map.get(fname, fname),
                "feed_type": ftype,
                "display_type": type_map.get(ftype, ftype),
                "quantity_as_fed_kg_per_day": round(float(ingredient_amounts_af[idx]), 2),
                "quantity_dm_kg_per_day": round(float(ingredient_amounts_dm[idx]), 2),
                "price_per_kg": round(float(f_nd["Fd_Cost"][idx]), 2),
                "total_cost": round(float(ingredient_amounts_af[idx] * f_nd["Fd_Cost"][idx]), 2),
                "contribution_percent": round((ingredient_amounts_af[idx] / sum(ingredient_amounts_af)) * 100, 2) if sum(ingredient_amounts_af) > 0 else 0
            })
            af_raw = float(ingredient_amounts_af[idx])
            if ftype == "Forage":
                fallback_forage_af += af_raw
            else:
                fallback_concentrate_af += af_raw
        except (ValueError, IndexError):
            continue

    # Forage-to-concentrate ratio on a fresh-matter (as-fed) basis, e.g. "60:40".
    # Prefer the engine's forage/concentrate proportion frames; fall back to the raw as-fed
    # totals accumulated above (forage = feed_type == "Forage"; concentrate side is everything
    # else, incl. minerals).
    forage_concentrate_ratio = forage_concentrate_ratio_from_proportions(
        post_results.get('dt_proportions'), post_results.get('dt_forages')
    )
    if forage_concentrate_ratio is None and feed_breakdown:
        forage_concentrate_ratio = compute_forage_concentrate_ratio(
            fallback_forage_af, fallback_concentrate_af
        )

    # 7. Evaluation Summary
    evaluation_summary = {
        "overall_status": "Adequate" if milk_support.get("DMI_Status") == "Adequate" else "Marginal",
        "limiting_factor": milk_production_analysis["limiting_nutrient"],
        "forage_concentrate_ratio": forage_concentrate_ratio
    }

    response_data = {
        "simulation_id": simulation_id,
        "report_id": report_id,
        "currency": currency,
        "country": country_name,
        "animal_information": animal_information,
        "evaluation_summary": evaluation_summary,
        "milk_production_analysis": milk_production_analysis,
        "intake_evaluation": intake_evaluation,
        "cost_analysis": cost_analysis,
        "methane_analysis": methane_analysis,
        "nutrient_balance": nutrient_balance,
        "feed_breakdown": feed_breakdown
    }

    return ensure_json_safe(response_data)
