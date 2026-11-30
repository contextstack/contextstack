<?php

namespace Sample;

use Doctrine\Inflector\InflectorFactory;

final class Title
{
    public static function plural(string $word): string
    {
        return InflectorFactory::create()->build()->pluralize($word);
    }
}
