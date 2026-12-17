"""`python -m jarvis.credcheck`: print yes/no for whether the SDK can resolve a credential.

No network call, and the credential value is never printed.
"""

from jarvis.brain.claude import ClaudeProvider

if __name__ == "__main__":
    p = ClaudeProvider(model="", effort="", max_tokens=1, system_prompt="")
    print("yes" if p.credential_present() else "no")
