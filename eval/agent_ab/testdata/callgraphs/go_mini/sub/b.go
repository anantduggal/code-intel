package sub

func Helper(n int) int { return n * 2 }

func Map[E any](xs []E, f func(E) E) []E {
	out := make([]E, 0, len(xs))
	for _, x := range xs {
		out = append(out, f(x))
	}
	return out
}
