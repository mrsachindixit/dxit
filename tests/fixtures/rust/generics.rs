//! Nested modules, generics and associated types.

pub mod math {
    /// A generic container.
    pub struct Holder<T> where T: Clone {
        pub item: T,
    }

    /// A trait with an associated type.
    pub trait Get {
        /// The output type.
        type Output;

        /// Returns the output.
        fn get(&self) -> Self::Output;
    }

    impl<T: Clone> Get for Holder<T> {
        type Output = T;

        fn get(&self) -> T {
            self.item.clone()
        }
    }
}

/// A top-level function.
pub fn make<T: Clone>(item: T) -> Holder<T> {
    Holder { item }
}
