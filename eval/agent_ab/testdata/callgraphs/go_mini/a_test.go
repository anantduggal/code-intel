package mini

import "testing"

func TestGet(t *testing.T) {
	if New().Get() != 5 {
		t.Fatal("bad")
	}
}
