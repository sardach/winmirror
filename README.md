# winmirror

`winmirror` es un espejo visual de ventanas X11 hecho para workflows ligeros en escritorio.

Permite:

- listar ventanas visibles
- seleccionar una ventana con el mouse
- abrir una vista espejo redimensionable
- mantener proporcion de escala
- modo always-on-top
- modo sin decoraciones
- interaccion experimental con la ventana origen
- recorte por coordenadas o con GUI

## Requisitos

- Python 3
- GTK 3 (`python-gobject`)
- X11
- `wmctrl`
- `xwininfo`
- `xdotool` solo para `--interactive`

## Uso rapido

```bash
./winmirror --help
./winmirror --list
./winmirror --pick
./winmirror --window-id 0x4600007 --always-on-top
./winmirror --pick --crop-gui
```

## Opciones utiles

- `--pick`: elegir ventana con mouse
- `--list`: listar ventanas y salir
- `--always-on-top`: mantener arriba
- `--no-decorations`: sin bordes
- `--interactive`: reenvia eventos a la ventana origen
- `--crop x,y,w,h`: capturar solo una region
- `--crop-gui`: recortar con controles graficos

## Nota

Este repo contiene la base simple de `winmirror` como herramienta separada.
La evolucion multi-ventana vive aparte en `winmirror-launcher`.

## Licencia

GPL-3.0-or-later.

Autor: JOSE MARIA RADILLO VILLEGAS.
Aliases: SARDACH / TELTIATZIN.
