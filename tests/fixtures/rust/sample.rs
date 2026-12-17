//! A fixture for the Rust outline.

/// A point in space.
#[derive(Debug, Clone)]
pub struct Point<T> {
    /// The x coordinate.
    pub x: T,
    /// The y coordinate.
    pub y: i32,
    hidden: bool,
}

impl<T> Point<T> {
    /// Constructs a point.
    pub fn new(x: T, y: i32) -> Self {
        Self { x, y }
    }

    /// Returns the origin.
    pub fn origin() -> Self {
        Self { x: 0.into(), y: 0 }
    }
}

/// A shape with an area.
pub trait Shape {
    /// The area of the shape.
    fn area(&self) -> f64;

    /// A name for the shape.
    fn name(&self) -> &str {
        "shape"
    }
}

/// A color.
pub enum Color {
    /// Red.
    Red,
    /// Green.
    Green,
    Blue = 3,
}

/// Another name for a point.
type Alias = Point<i32>;

/// The largest size.
const MAX: i32 = 100;

/// A global counter.
static COUNTER: usize = 0;
