package mini

import "example.com/mini/sub"

var Default = New()

type T[K comparable] struct{ n int }

func New() *T[int] {
	return &T[int]{n: sub.Helper(1)}
}

func (t *T[K]) Get() int {
	f := func() int { return sub.Helper(t.n) }
	return f() + t.inc()
}

func (t T[K]) inc() int { return t.n + 1 }

func init() {
	_ = sub.Map([]int{1}, func(x int) int { return x })
	_ = func() int { return sub.Helper(2) }()
}
