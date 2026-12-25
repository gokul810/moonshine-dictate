#!/bin/sh
# Short alias for mdictate: md quit | md start | md stop | md cancel | md status
exec "${MDICTATE:-$HOME/.local/bin/mdictate}" "$@"
