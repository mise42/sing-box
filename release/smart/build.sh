#!/usr/bin/env bash
set -euo pipefail

platform=${1:?platform}
version=${2:?version}
out=${3:?output directory}
case "$platform" in
  linux-x64) export GOOS=linux GOARCH=amd64 GOAMD64=v1 ;;
  linux-arm64) export GOOS=linux GOARCH=arm64 GOARM64=v8.0 ;;
  darwin-arm64) export GOOS=darwin GOARCH=arm64 GOARM64=v8.0 ;;
  *) exit 2 ;;
esac
[[ $version =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$ ]] || exit 2
export CGO_ENABLED=0
mkdir -p "$out"
binary="$out/sing-box-$platform"
go build -mod=readonly -trimpath -buildvcs=false \
  -tags with_quic,with_utls,with_clash_api \
  -ldflags "-s -w -buildid= -X github.com/sagernet/sing-box/constant.Version=$version" \
  -o "$binary" ./cmd/sing-box
file "$binary"
go version -m "$binary" | grep -E 'go1\.|build[[:space:]]+(CGO_ENABLED|GOOS|GOARCH|GOARM64|GOAMD64|-tags)='
if [[ $GOOS == linux ]]; then
  readelf -lW "$binary" > "$out/segments.txt"
  readelf -dW "$binary" > "$out/dynamic.txt"
  if grep -E 'INTERP|NEEDED' "$out/segments.txt" "$out/dynamic.txt"; then
    echo 'Unexpected dependency on a dynamic loader or shared library' >&2
    exit 1
  fi
fi
