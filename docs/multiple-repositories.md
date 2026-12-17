# Multiple repositories

When the repositories an agent works across are checked out side by side, link them. `--discover` reads the build files of the folders directly inside the folder it is given (`pom.xml`, Gradle, `package.json`, `pyproject.toml`, `Cargo.toml`, `go.mod`; read as data, never run) and links every repository that this one declares as a dependency (upstream) or that declares this one (downstream). Each line shows the declaration (`npm: @acme/lib ^1.2.0 (lib is 1.3.0)`) and says when the checkout's version is outside the declared range (`(lib is 0.4.2, not in ~=0.5)`). A repository whose build files name no coordinates is linked by hand with `dx link <folder>`. The links are kept in `.dixit/links.json`, which stays on this machine. Only links that `dx link` wrote on this machine are followed, and a link must point to a local folder, not a network share.

```
cd lib
dx link --discover ..
```

From then on `dx repos` shows the linked repositories and who uses whom, and `--repo all` on `def`, `refs`, `deps` and `dependents` answers from the linked checkouts as well, refreshing their indexes first. A row of another repository is written `<repo>:<path>`, where `<repo>` is the name of its folder (so `../<repo>/<path>` is the file); the Maven artifactId is shown as evidence, and `--repo` accepts it as an alias when it names exactly one repository. The outputs below come from the small repositories of the test workspace (`tests/test_xrepo.py`: `lib`, `mid` and `app`, and `notes`, a Gradle project), run in `lib` after each of the three Maven projects ran `dx link --discover ..`:

```
$ dx link --discover ..
# lib  link --discover  2 linked  detected  fresh
app  downstream  pom: org.fx:lib 1.1
mid  downstream  pom: org.fx:lib 1.0 (lib is 1.1)
no build coordinates (link by hand): notes

$ dx repos
# lib  repos  2 linked  0 via  0 imported  import-resolved  cached, app cached, mid cached
lib  this  @-  cached
app  linked  @-  cached
mid  linked  @-  cached
edges: 3
app uses lib: 2 files  pom: org.fx:lib 1.1
app uses mid: 2 files  pom: org.fx:mid 1.0
mid uses lib: 3 files  pom: org.fx:lib 1.0 (lib is 1.1)

$ dx dependents Core --repo all --depth 2
# src/main/java/org/fx/lib/Core.java  dependents  8 file(s)  import-resolved  cached, app cached, mid cached
src/main/java/org/fx/lib/Text.java  Core
app:src/main/java/org/fx/app/Main.java  Core
app:src/main/java/org/fx/app/Report.java  Core
mid:src/main/java/org/fx/mid/Checks.java  Core
mid:src/main/java/org/fx/mid/Filter.java  Core
mid:src/main/java/org/fx/mid/Service.java  Core
depth 2: 2 file(s)
app:src/main/java/org/fx/app/Batch.java  via mid:src/main/java/org/fx/mid/Service.java
app:src/main/java/org/fx/app/Runner.java  via app:src/main/java/org/fx/app/Main.java

$ dx refs Core.isBlank --repo all
# refs Core.isBlank  5 line(s) in 5 file(s)  import-resolved+name-match  cached, app cached, mid cached
type: org.fx.lib.Core in lib
name-match: 2 line(s) through a static wildcard import or inside the type
src/main/java/org/fx/lib/Core.java:11  in trim  (inside the type, name-match)  return isBlank(s) ? EMPTY : s.trim();
app:src/main/java/org/fx/app/Report.java:7  in line  (static import *, name-match)  return isBlank(s) ? EMPTY : s;
mid:src/main/java/org/fx/mid/Checks.java:7  in ok  (static import)  return !isBlank(s);
mid:src/main/java/org/fx/mid/Filter.java:8  in blanks  return items.stream().filter(Core::isBlank).count();
mid:src/main/java/org/fx/mid/Service.java:7  in run  if (Core.isBlank(s)) {
```

`mid` has a `Core` of its own (`org.fx.mid.util.Core`, with its own `isBlank`); its callers are not in these answers, because each file's names are resolved with that file's own package and imports. The commit column shows `@-` here because the test workspace has no git.

How current each answer is: a directly linked repository is refreshed like this one, and the header's origin field names each index (`cached, app cached, mid refreshed 1`). A repository reached through a link of a link (shown as `via <repo>` in `dx repos`) is only read, never written; when its files changed since its index was built, the answer says `note: <repo> index is out of date (N files changed); run dx index there`. Without checkouts, `dx export` in each repository and `dx import <file> --as <name>` here give the same `dependents` rows and the same `refs` lines (without their source text) from the metadata files (format 2), with a note when a file is older than 30 days. The [`dx user guide`](user-guide.md#what-each-command-reads-and-its-limits) explains what commands read and their limits.
