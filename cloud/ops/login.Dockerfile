FROM ghcr.io/thisnick/agent-wechat-native@sha256:e8759b2479dcdf6d1016add6e966aa0d5202bc7b16b3f71b5559cc3622a50165 AS cli
FROM python:3.13-slim@sha256:6d68eb6310a906f26c7638eb6ea7557d4261662df3181af2f80f1f9a7e34c549
COPY --from=cli /usr/local/bin/wx /usr/local/bin/wx
USER 24362:24362
ENTRYPOINT ["python", "-IBu", "/app/login.py", "serve"]
