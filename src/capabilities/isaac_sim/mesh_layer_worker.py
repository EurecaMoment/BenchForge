"""Export one large mesh attribute in a separate OpenUSD process."""

import sys


def main():
    import numpy as np
    from pxr import Sdf, Work

    Work.SetConcurrencyLimit(4)

    buffer, destination, attr_path, type_name, uniform, custom = sys.argv[1:]
    path = Sdf.Path(attr_path)
    value_type = Sdf.ValueTypeNames.Find(type_name)
    layer = Sdf.Layer.CreateAnonymous('.usda')
    prim = Sdf.CreatePrimInLayer(layer, path.GetPrimPath())
    variability = Sdf.VariabilityUniform if uniform == '1' else Sdf.VariabilityVarying
    attr = Sdf.AttributeSpec(prim, path.name, value_type, variability, custom == '1')
    data = np.load(buffer, mmap_mode='r', allow_pickle=False)
    attr.default = type(value_type.defaultValue).FromNumpy(data)
    if not layer.Export(destination):
        raise ValueError(f'Could not export USD layer {destination}')


if __name__ == '__main__':
    main()
