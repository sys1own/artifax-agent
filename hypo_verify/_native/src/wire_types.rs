//! Wire-level enums shared by the holographic HIN, CSEL e-graph and Buckingham-Pi modules.
//!
//! Extracted from the retired `uast.rs` so no UAST machinery is required.

use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum WireRole {
    ControlParam,
    #[default]
    DynamicState,
    DerivedObservable,
    ConservationAux,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
#[repr(u8)]
pub enum PurityTag {
    #[default]
    Pure = 0,
    Projected = 1,
    Stabilized = 2,
    Recalibrated = 3,
}

impl PurityTag {
    pub fn join(self, other: Self) -> Self {
        self.max(other)
    }
}
