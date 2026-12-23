import com.sun.source.tree.*;
import com.sun.source.util.JavacTask;
import com.sun.source.util.TreeScanner;
import javax.tools.*;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.util.*;
import java.util.stream.Collectors;

public final class JavaIndex {
    private static String quote(String text) {
        StringBuilder out = new StringBuilder("\"");
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            if (c == '"' || c == '\\') {
                out.append('\\').append(c);
            } else if (c < 32) {
                out.append(String.format("\\u%04x", (int) c));
            } else {
                out.append(c);
            }
        }
        return out.append('"').toString();
    }

    private static String array(Collection<String> items) {
        return items.stream().map(JavaIndex::quote).collect(Collectors.joining(",", "[", "]"));
    }

    private static final class FileScanner extends TreeScanner<Void, Void> {
        final List<String> types = new ArrayList<>();
        final List<String> methods = new ArrayList<>();
        final Set<String> references = new LinkedHashSet<>();
        final Deque<String> enclosing = new ArrayDeque<>();

        @Override
        public Void visitClass(ClassTree node, Void unused) {
            String name = node.getSimpleName().toString();
            if (!name.isEmpty()) {
                enclosing.addLast(name);
                types.add(String.join(".", enclosing));
            }
            super.visitClass(node, unused);
            if (!name.isEmpty()) {
                enclosing.removeLast();
            }
            return null;
        }

        @Override
        public Void visitMethod(MethodTree node, Void unused) {
            methods.add(String.join(".", enclosing) + "#" + node.getName());
            return super.visitMethod(node, unused);
        }

        @Override
        public Void visitIdentifier(IdentifierTree node, Void unused) {
            references.add(node.getName().toString());
            return super.visitIdentifier(node, unused);
        }

        @Override
        public Void visitMemberSelect(MemberSelectTree node, Void unused) {
            if (node.getExpression() instanceof IdentifierTree
                    || node.getExpression() instanceof MemberSelectTree) {
                references.add(node.toString());
            }
            return super.visitMemberSelect(node, unused);
        }
    }

    public static void main(String[] args) throws IOException {
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        DiagnosticCollector<JavaFileObject> diagnostics = new DiagnosticCollector<>();
        Path root = Path.of("").toAbsolutePath();
        try (StandardJavaFileManager files = compiler.getStandardFileManager(
                diagnostics, Locale.ROOT, StandardCharsets.UTF_8)) {
            var sources = files.getJavaFileObjectsFromStrings(Arrays.asList(args));
            JavacTask task = (JavacTask) compiler.getTask(
                null, files, diagnostics, List.of("-proc:none"), null, sources);
            var units = task.parse();
            Map<java.net.URI, Long> errors = diagnostics.getDiagnostics().stream()
                .filter(d -> d.getKind() == Diagnostic.Kind.ERROR && d.getSource() != null)
                .collect(Collectors.groupingBy(d -> d.getSource().toUri(), Collectors.counting()));
            for (CompilationUnitTree unit : units) {
                Path source = Path.of(unit.getSourceFile().toUri());
                FileScanner scanner = new FileScanner();
                scanner.scan(unit, null);
                String pkg = unit.getPackageName() == null ? "" : unit.getPackageName().toString();
                List<String> imports = unit.getImports().stream().map(
                    tree -> (tree.isStatic() ? "static " : "") + tree.getQualifiedIdentifier()
                ).collect(Collectors.toList());
                System.out.println("{\"path\":" + quote(root.relativize(source).toString())
                    + ",\"package\":" + quote(pkg)
                    + ",\"types\":" + array(scanner.types)
                    + ",\"methods\":" + array(scanner.methods)
                    + ",\"imports\":" + array(imports)
                    + ",\"references\":" + array(scanner.references)
                    + ",\"parse_errors\":" + errors.getOrDefault(unit.getSourceFile().toUri(), 0L)
                    + "}");
            }
        }
    }
}
