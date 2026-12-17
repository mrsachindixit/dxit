package demo

// Good returns one.
func Good() int {
	return 1
}

func Broken() int {
	return
	???
}
