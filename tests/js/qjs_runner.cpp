// qjs_runner - run controller-script tests in a plain QJSEngine, set up the way
// Mixxx 2.5.6 sets up its controller script engine, against the system
// libQt6Qml (the library /usr/bin/mixxx links).
//
// Mirrors ControllerScriptEngineBase/Legacy (2.5.6):
//  - installExtensions(QJSEngine::ConsoleExtension) only: no setTimeout, no
//    XMLHttpRequest (controllerscriptenginebase.cpp)
//  - each script file is evaluated as evaluate(content + "\n", fileName)
//    (controllerscriptenginelegacy.cpp)
//  - init/shutdown are found via globalObject().property(prefix)
//
// Usage: qjs_runner [--prefix NAME] file.js [file.js ...]
//   Evaluates the files in order. With --prefix, fails (exit 4) unless the
//   global object has that property as an object, as Mixxx requires. Then, if
//   a global function __main exists, calls it and prints its result (a string)
//   on stdout. Exit 1 on any JS error (message and line on stderr).
#include <QCoreApplication>
#include <QFile>
#include <QJSEngine>
#include <QJSValue>
#include <QStringList>
#include <cstdio>

static bool readFile(const QString& path, QString* out) {
    QFile f(path);
    if (!f.open(QIODevice::ReadOnly | QIODevice::Text)) {
        return false;
    }
    *out = QString::fromUtf8(f.readAll()) + QStringLiteral("\n");
    return true;
}

static void printError(const char* where, const QJSValue& v) {
    fprintf(stderr, "ERROR %s: %s (file %s, line %d)\n", where, qPrintable(v.toString()),
            qPrintable(v.property(QStringLiteral("fileName")).toString()),
            v.property(QStringLiteral("lineNumber")).toInt());
}

int main(int argc, char** argv) {
    QCoreApplication app(argc, argv);
    QStringList args = app.arguments();
    args.removeFirst();
    QString prefix;
    if (args.size() >= 2 && args[0] == QStringLiteral("--prefix")) {
        prefix = args[1];
        args = args.mid(2);
    }
    if (args.isEmpty()) {
        fprintf(stderr, "usage: qjs_runner [--prefix NAME] file.js [file.js ...]\n");
        return 2;
    }

    QJSEngine engine;
    engine.installExtensions(QJSEngine::ConsoleExtension);
    fprintf(stderr, "qjs_runner: Qt runtime %s (headers %s)\n", qVersion(), QT_VERSION_STR);
    {
        // The harness is only meaningful against the Qt that Mixxx links; headers of
        // another minor version could hide ABI/behaviour differences.
        const QStringList rt = QString::fromLatin1(qVersion()).split(QLatin1Char('.'));
        const QStringList hd = QStringLiteral(QT_VERSION_STR).split(QLatin1Char('.'));
        if (rt.mid(0, 2) != hd.mid(0, 2)) {
            fprintf(stderr, "WARNING Qt headers %s do not match runtime %s (major.minor)\n",
                    QT_VERSION_STR, qVersion());
        }
    }

    for (const QString& path : args) {
        QString code;
        if (!readFile(path, &code)) {
            fprintf(stderr, "ERROR cannot read %s\n", qPrintable(path));
            return 3;
        }
        QJSValue r = engine.evaluate(code, path);
        if (r.isError()) {
            printError(qPrintable(path), r);
            return 1;
        }
    }

    if (!prefix.isEmpty()) {
        QJSValue obj = engine.globalObject().property(prefix);
        if (!obj.isObject()) {
            fprintf(stderr, "ERROR globalObject().property(\"%s\") is not an object; "
                            "Mixxx would never call init()\n",
                    qPrintable(prefix));
            return 4;
        }
    }

    QJSValue mainFn = engine.globalObject().property(QStringLiteral("__main"));
    if (mainFn.isCallable()) {
        QJSValue r = mainFn.call();
        if (r.isError()) {
            printError("__main", r);
            return 1;
        }
        QByteArray out = r.toString().toUtf8();
        fwrite(out.constData(), 1, static_cast<size_t>(out.size()), stdout);
        fputc('\n', stdout);
    }
    return 0;
}
