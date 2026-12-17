// Package demo shows the Go outline on a small fixture.

package demo

// MaxSize is the largest size.
const MaxSize = 100

var (
	// Name is the greeting name.
	Name  = "world"
	Other int
)

// Greeter greets a person.
type Greeter struct {
	// Name is the greeting name.
	Name  string
	Count int
	*Base
}

// Greet returns a greeting for the person.
func (g *Greeter) Greet(prefix string, times ...int) string {
	return prefix
}

// Reset clears the count.
func (g Greeter) Reset() {
}

// Greet builds a greeting.
func Greet(name string) string {
	return "hi " + name
}

// Box holds a value of any type.
type Box[T any] struct {
	Value T
}

// First returns the first item.
func First[T comparable](items []T) T {
	return items[0]
}

// Alias is another name for Greeter.
type Alias = Greeter

// Stringer prints a string.
type Stringer interface {
	// String returns the value.
	String() string
	Len() int
}
