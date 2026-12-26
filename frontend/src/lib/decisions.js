export const DECISIONS = {
  OIL_CONFIRMED: 'Oil spill confirmed',
  NOT_OIL: 'Not an oil spill',
  MORE_CHECKS: 'More checks needed',
}

export const decisionBy = (d) => `${d.name} (${d.name_verified ? 'signed in' : 'name not verified'})`
