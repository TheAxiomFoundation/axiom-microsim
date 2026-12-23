/**
 * Pinned rules, engine, and population versions copied from modal_app.py and
 * axiom_microsim/data/populace_loader.py. Kept in sync by tests/test_pin_stamps.py.
 */
export const RULES_PIN_DATE = "May 15, 2026";
export const ENGINE_VERSION = "v0.2.4-co-snap-artifact";
export const AXIOM_RULES_ENGINE_SHA = "f2412104e45c49d5b90818da38211fac70419d52";
export const RULESPEC_US_SHA = "d9a03f172d5d2753ec3557b4e56f778f7f72b819";
export const RULESPEC_US_CO_SHA = "ba00673d73c19f262d542cfa597b0b365a1313b7";
export const POPULACE_US_REVISION =
  "populace-us-2024-f0af251-703bd81a565c-20260620T201958Z";
export const POPULACE_US_BUILT_WITH = "policyengine-us==1.729.0";
export const POLICYENGINE_US_VERSION = "1.755.5";

const POPULACE_BUILT_PE = POPULACE_US_BUILT_WITH.replace(
  /^policyengine-us==/,
  "PolicyEngine-US ",
);

export const MICROSIM_AS_OF_LINE =
  `Configured pins (Modal backend deployed separately): ` +
  `rules pinned ${RULES_PIN_DATE} (` +
  `rulespec-us ${RULESPEC_US_SHA.slice(0, 8)}, ` +
  `rulespec-us-co ${RULESPEC_US_CO_SHA.slice(0, 8)}); ` +
  `axiom-rules-engine ${AXIOM_RULES_ENGINE_SHA.slice(0, 8)} ` +
  `(Modal image ${ENGINE_VERSION}); ` +
  `dataset ${POPULACE_US_REVISION} (built with ${POPULACE_BUILT_PE}); ` +
  `PolicyEngine-US ${POLICYENGINE_US_VERSION} for comparisons.`;

export function currentLawAsOfLine(year: number): string {
  return (
    `Current-law values: tax year ${year}; SNAP fiscal year ${year} ` +
    `(rules pinned ${RULES_PIN_DATE}: ` +
    `rulespec-us ${RULESPEC_US_SHA.slice(0, 8)}, ` +
    `rulespec-us-co ${RULESPEC_US_CO_SHA.slice(0, 8)}).`
  );
}
