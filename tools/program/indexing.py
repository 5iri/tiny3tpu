"""Compact static tensor address maps; storage depends on rank, not elements."""
from dataclasses import dataclass
import math
import numpy as np


def strides(shape):
    return tuple(math.prod(shape[i+1:]) for i in range(len(shape)))


@dataclass(frozen=True)
class AffineMap:
    shape: tuple
    steps: tuple
    offset: int = 0

    def __len__(self):return math.prod(self.shape)

    def __getitem__(self,index):
        if index<0 or index>=len(self):raise IndexError(index)
        return self.offset+sum((index//s)%d*t for d,s,t in zip(self.shape,strides(self.shape),self.steps))

    def expression(self,index):
        if identity_map(self):return index
        terms=[str(self.offset)] if self.offset else []
        for dim,stride,step in zip(self.shape,strides(self.shape),self.steps):
            if dim>1 and step:terms.append(f'((({index})/{stride})%{dim})*{step}')
        return '('+'+'.join(terms)+')' if terms else '0'


@dataclass(frozen=True)
class ComposedMap:
    outer: object
    inner: object
    def __len__(self):return len(self.inner)
    def __getitem__(self,index):return self.outer[self.inner[index]]


def identity_map(mapping):
    if isinstance(mapping,range):return mapping.start==0 and mapping.step==1
    if isinstance(mapping,AffineMap):
        return mapping.offset==0 and all(d==1 or s==t for d,s,t in zip(mapping.shape,mapping.steps,strides(mapping.shape)))
    if isinstance(mapping,ComposedMap):return identity_map(mapping.outer) and identity_map(mapping.inner)
    return all(i==v for i,v in enumerate(mapping))


def valid_map(mapping,count,limit,minimum=0):
    if len(mapping)!=count:return False
    if isinstance(mapping,range):
        return not count or minimum<=min(mapping[0],mapping[-1]) and max(mapping[0],mapping[-1])<limit
    if isinstance(mapping,AffineMap):
        return (len(mapping.shape)==len(mapping.steps) and all(d>0 for d in mapping.shape)
                and all(s>=0 for s in mapping.steps) and mapping.offset>=minimum
                and mapping.offset+sum((d-1)*s for d,s in zip(mapping.shape,mapping.steps))<limit)
    if isinstance(mapping,ComposedMap):
        return valid_map(mapping.inner,count,len(mapping.outer)) and valid_map(mapping.outer,len(mapping.outer),limit,minimum)
    return all(isinstance(i,int) and minimum<=i<limit for i in mapping)


def compose_maps(outer,inner):
    if identity_map(outer):return inner
    if len(inner)==len(outer) and identity_map(inner):return outer
    if isinstance(outer,(range,AffineMap,ComposedMap)) or isinstance(inner,(range,AffineMap,ComposedMap)):
        return ComposedMap(outer,inner)
    return [outer[i] for i in inner]


def map_array(mapping):
    if isinstance(mapping,range):return np.arange(mapping.start,mapping.stop,mapping.step,dtype=np.int64)
    if isinstance(mapping,AffineMap):
        index=np.arange(len(mapping),dtype=np.int64);out=np.full(len(mapping),mapping.offset,dtype=np.int64)
        for dim,stride,step in zip(mapping.shape,strides(mapping.shape),mapping.steps):
            if dim>1 and step:out+=(index//stride)%dim*step
        return out
    if isinstance(mapping,ComposedMap):return map_array(mapping.outer)[map_array(mapping.inner)]
    return np.asarray(mapping,dtype=np.int64)
