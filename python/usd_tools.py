"""usdcat / usdtree / usdchecker / usdzip on top of the usd-core wheel.

Pixar's own versions of these are C++ binaries since USD 25, and the pip wheel
does not ship them, so these are small python equivalents with the common flags.
The tool is picked by argv[1] (the wrappers pass it).
"""

import argparse
import os
import sys

from pxr import Ar, Sdf, Usd, UsdGeom, UsdUtils, UsdValidation


def usdcat(argv):
    parser = argparse.ArgumentParser(prog="usdcat", description="Print or convert USD layers (.usda/.usdc/.usd/.usdz).")
    parser.add_argument("inputs", nargs="+", help="input file(s)")
    parser.add_argument("-o", "--out", help="write to this file (format from its extension) instead of stdout")
    parser.add_argument("--usdFormat", choices=["usda", "usdc"], help="format for -o when the extension is .usd")
    parser.add_argument("-f", "--flatten", action="store_true", help="compose the stage and flatten it")
    parser.add_argument("--flattenLayerStack", action="store_true", help="flatten only the root layer stack")
    parser.add_argument("--mask", help="comma separated prim paths to load when flattening")
    args = parser.parse_args(argv)
    if args.out and len(args.inputs) > 1:
        parser.error("-o takes one input")
    status = 0
    for path in args.inputs:
        if args.flatten or args.flattenLayerStack:
            if args.mask:
                mask = Usd.StagePopulationMask([Sdf.Path(each) for each in args.mask.split(",")])
                stage = Usd.Stage.OpenMasked(path, mask)
            else:
                stage = Usd.Stage.Open(path)
            if not stage:
                print(f"usdcat: could not open {path}", file=sys.stderr)
                status = 1
                continue
            layer = UsdUtils.FlattenLayerStack(stage) if args.flattenLayerStack else stage.Flatten()
        else:
            layer = Sdf.Layer.FindOrOpen(path)
            if not layer:
                print(f"usdcat: could not open {path}", file=sys.stderr)
                status = 1
                continue
        if args.out:
            file_args = {"format": args.usdFormat} if args.usdFormat else {}
            if not layer.Export(args.out, args=file_args):
                print(f"usdcat: could not write {args.out}", file=sys.stderr)
                status = 1
        else:
            sys.stdout.write(layer.ExportToString())
    return status


def usdtree(argv):
    parser = argparse.ArgumentParser(prog="usdtree", description="Print the prim tree of a USD stage.")
    parser.add_argument("input")
    parser.add_argument("-u", "--unloaded", action="store_true", help="do not load payloads")
    parser.add_argument("-a", "--attributes", action="store_true", help="show authored attributes")
    parser.add_argument("-m", "--metadata", action="store_true", help="show authored prim metadata")
    parser.add_argument("-s", "--simple", action="store_true", help="names only, no type or specifier")
    parser.add_argument("-f", "--flatten", action="store_true", help="(accepted for compatibility; the composed stage is always shown)")
    args = parser.parse_args(argv)
    load = Usd.Stage.LoadNone if args.unloaded else Usd.Stage.LoadAll
    stage = Usd.Stage.Open(args.input, load)
    if not stage:
        print(f"usdtree: could not open {args.input}", file=sys.stderr)
        return 1

    def label(prim):
        if args.simple:
            return prim.GetName()
        specifier = {Sdf.SpecifierDef: "def", Sdf.SpecifierOver: "over", Sdf.SpecifierClass: "class"}[prim.GetSpecifier()]
        type_name = prim.GetTypeName()
        text = f"{specifier} {type_name + ' ' if type_name else ''}{prim.GetName()}"
        schemas = prim.GetAppliedSchemas()
        if schemas:
            text += f" ({', '.join(schemas)})"
        if prim == stage.GetDefaultPrim():
            text += " [default]"
        return text

    def walk(prim, prefix, last):
        branch = "`--" if last else "|--"
        print(f"{prefix}{branch}{label(prim)}")
        child_prefix = prefix + ("    " if last else "|   ")
        if args.metadata:
            for key, value in sorted(prim.GetAllAuthoredMetadata().items()):
                if key not in ("specifier", "typeName"):
                    print(f"{child_prefix}  ({key} = {value})")
        if args.attributes:
            for attribute in prim.GetAuthoredAttributes():
                value = attribute.Get()
                text = repr(value)
                if len(text) > 80:
                    text = text[:77] + "..."
                print(f"{child_prefix}  .{attribute.GetName()} = {text}")
        children = list(prim.GetAllChildren())
        for index, child in enumerate(children):
            walk(child, child_prefix, index == len(children) - 1)

    print("/")
    roots = list(stage.GetPseudoRoot().GetAllChildren())
    for index, prim in enumerate(roots):
        walk(prim, "", index == len(roots) - 1)
    return 0


def usdchecker(argv):
    parser = argparse.ArgumentParser(prog="usdchecker", description="Validate a USD stage with USD's validation framework.")
    parser.add_argument("input", nargs="?")
    parser.add_argument("--strict", action="store_true", help="exit 1 on warnings too")
    parser.add_argument("--includeKeywords", help="only run validators with these comma separated keywords")
    parser.add_argument("--noAssetChecks", action="store_true", help="skip the stage metadata checker")
    parser.add_argument("--rootPackageOnly", action="store_true", help="for a usdz, check only the root package")
    parser.add_argument("--dumpRules", action="store_true", help="list the validators that would run")
    args = parser.parse_args(argv)

    registry = UsdValidation.ValidationRegistry()
    if args.includeKeywords:
        metadata = registry.GetValidatorMetadataForKeywords(args.includeKeywords.split(","))
    else:
        metadata = registry.GetAllValidatorMetadata()
    skip = {"usdValidation:StageMetadataChecker"} if args.noAssetChecks else set()
    skip.add("usdUtilsValidators:UsdzPackageValidator" if args.rootPackageOnly else "usdUtilsValidators:RootPackageValidator")
    metadata = sorted([each for each in metadata if each.name not in skip], key=lambda each: each.name)
    if args.dumpRules:
        for each in metadata:
            print(f"[{each.name}]\n\tDoc: {each.doc}")
    if not args.input:
        return 0 if args.dumpRules else parser.error("give a file to check")

    stage = Usd.Stage.Open(args.input)
    if not stage:
        print(f"usdchecker: could not open {args.input}", file=sys.stderr)
        return 1
    validators = registry.GetOrLoadValidatorsByName([each.name for each in metadata if not each.isSuite])
    suites = registry.GetOrLoadValidatorSuitesByName([each.name for each in metadata if each.isSuite])
    context = UsdValidation.ValidationContext(validators + suites) if suites else UsdValidation.ValidationContext(validators)
    errors = context.Validate(stage)
    failed = False
    for error in errors:
        kind = error.GetType()
        is_error = kind == UsdValidation.ValidationErrorType.Error or (
            args.strict and kind == UsdValidation.ValidationErrorType.Warn
        )
        failed = failed or is_error
        print(error.GetErrorAsString())
    if failed:
        print("Failed!")
        return 1
    print("Success!")
    return 0


def usdzip(argv):
    parser = argparse.ArgumentParser(prog="usdzip", description="Package a USD file and its dependencies into a .usdz, or list one.")
    parser.add_argument("output", nargs="?", help="the .usdz to write")
    parser.add_argument("-a", "--asset", help="the root USD file; its dependencies are packaged with it")
    parser.add_argument("--arkitAsset", help="like --asset but flattens and checks for ARKit/AR Quick Look")
    parser.add_argument("-l", "--list", metavar="USDZ", help="list the files inside a .usdz")
    parser.add_argument("-d", "--dumpContents", metavar="USDZ", help="list the files inside a .usdz with offsets and sizes")
    args = parser.parse_args(argv)
    listing = args.list or args.dumpContents
    if listing:
        zip_file = Sdf.ZipFile.Open(listing)
        if not zip_file:
            print(f"usdzip: could not open {listing}", file=sys.stderr)
            return 1
        for name in zip_file.GetFileNames():
            if args.dumpContents:
                info = zip_file.GetFileInfo(name)
                print(f"{name}  offset={info.dataOffset} size={info.size}")
            else:
                print(name)
        return 0
    if not args.output or not (args.asset or args.arkitAsset):
        parser.error("give an output .usdz and --asset (or --arkitAsset), or --list")
    if not args.output.endswith(".usdz"):
        parser.error("output must end in .usdz")
    if args.arkitAsset:
        ok = UsdUtils.CreateNewARKitUsdzPackage(Sdf.AssetPath(args.arkitAsset), args.output)
    else:
        ok = UsdUtils.CreateNewUsdzPackage(Sdf.AssetPath(args.asset), args.output)
    if not ok:
        print("usdzip: failed", file=sys.stderr)
        return 1
    return 0


TOOLS = {"usdcat": usdcat, "usdtree": usdtree, "usdchecker": usdchecker, "usdzip": usdzip}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in TOOLS:
        print(f"usage: usd_tools.py {{{','.join(TOOLS)}}} ...", file=sys.stderr)
        sys.exit(2)
    sys.exit(TOOLS[sys.argv[1]](sys.argv[2:]))
