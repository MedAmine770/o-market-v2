// Caddy as its own release builds it, but with today's Go and libraries. Official
// builds keep the versions of their release day, known flaws included.
package main

import (
	caddycmd "github.com/caddyserver/caddy/v2/cmd"

	_ "github.com/caddyserver/caddy/v2/modules/standard"
)

func main() {
	caddycmd.Main()
}
