FROM golang:1.27 AS build
WORKDIR /src
COPY go.mod ./
COPY *.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags='-s -w' -o /probe .

FROM gcr.io/distroless/static:nonroot
COPY --from=build /probe /probe
USER nonroot
ENTRYPOINT ["/probe"]
