package demo

// Join concatenates parts with a separator.
func Join(separator string, parts ...string) (
	result string,
	count int,
) {
	return separator, len(parts)
}

var single = 1

var a, b int

// Pair holds two values of the same type.
type Pair struct {
	A, B int
}
