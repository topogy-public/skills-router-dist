"""What Claude Code developers are told when the router is off for want of a library.

Kept free of imports with side effects (above all `lib`, which resolves the library when
imported), so SessionStart can use these under either harness at module level, and
lib and access.py can share them with it.
"""

CLAUDE_LIBRARY_NOT_SET_UP = ("Topogy Router is off: no skills library is installed. "
                             "Ask your admin to add the Topogy settings from the setup page.")
CLAUDE_LIBRARY_NOT_FETCHED = ("Topogy Router is off: your skills library hasn't downloaded yet. "
                              "Start a new session to try again.")
# The settings list the org's marketplace but turn none of its plugins on, so Claude Code
# never installs the library. Nothing here needs an admin.
CLAUDE_LIBRARY_NOT_ENABLED = ("Topogy Router is off: your skills library isn't turned on. "
                              "Type `/plugin install {library}@{marketplace}`, then start a new session.")
# The same, when Claude Code's copy of the marketplace can't be read for the library's name.
CLAUDE_LIBRARY_NOT_ENABLED_UNNAMED = ("Topogy Router is off: your skills library isn't turned on. "
                                      "Type `/plugin`, install the library from the {marketplace} "
                                      "marketplace, then start a new session.")
