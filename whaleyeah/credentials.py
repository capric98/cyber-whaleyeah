def remove_credentials(content: str, credentials: list[str]) -> str:
    for credential in credentials:
        content = content.replace(credential, "*" * len(credential))
    return content
