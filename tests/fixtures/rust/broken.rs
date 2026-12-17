//! A fixture with a syntax error.

/// A working function.
fn good() -> i32 {
    1
}

fn broken() -> i32 {
    let x = ;
    x
}
